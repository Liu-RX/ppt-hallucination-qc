#!/usr/bin/env python3
"""Partition original archive JSONL records by hallucination-QC disposition."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import time
import uuid

from review_lite import save
from run_archive_qc import read_jsonl

CATEGORIES=('retain','exclude','unresolved','not_applicable')


def safe_relative(value):
    path=Path(value)
    if path.is_absolute() or not path.parts or '..' in path.parts:
        raise ValueError('unsafe source_relative: '+str(value))
    return path


def load_decisions(run):
    decisions={}
    result_paths=sorted(Path(run).glob('*/results/**/*.hallucination.jsonl'))
    if not result_paths:raise ValueError('no archive QC result files found under '+str(run))
    for result_path in result_paths:
        for row in read_jsonl(result_path):
            source=str(Path(row.get('source','')).resolve())
            line=row.get('line');category=row.get('final_disposition')
            if not source or not isinstance(line,int) or line<1:
                raise ValueError('result is missing source or physical line: '+str(result_path))
            if category not in CATEGORIES:
                raise ValueError(f'unsupported final disposition {category!r} in {result_path}')
            key=(source,line)
            if key in decisions:raise ValueError(f'duplicate decision for {source}:{line}')
            decisions[key]=category
    return decisions


def atomic_csv(path,fieldnames,rows):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        with temporary.open('w',encoding='utf-8-sig',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=fieldnames);writer.writeheader();writer.writerows(rows)
        temporary.replace(path)
    finally:
        if temporary.exists():temporary.unlink()


def export_source(plan_row,decisions,out):
    source=Path(plan_row['source']).resolve();relative=safe_relative(plan_row['source_relative'])
    stat=source.stat()
    if stat.st_size!=plan_row['bytes'] or stat.st_mtime_ns!=plan_row['mtime_ns']:
        raise ValueError('source changed since run planning: '+str(source))
    targets={category:Path(out)/category/relative for category in CATEGORIES}
    temporaries={category:path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp') for category,path in targets.items()}
    streams={};hashes={category:hashlib.sha256() for category in CATEGORIES}
    counts={category:0 for category in CATEGORIES};source_hash=hashlib.sha256();blank_lines=0;seen=set()
    try:
        for category,path in temporaries.items():
            path.parent.mkdir(parents=True,exist_ok=True);streams[category]=path.open('wb')
        with source.open('rb') as input_stream:
            for line_number,raw in enumerate(input_stream,1):
                source_hash.update(raw)
                if not raw.strip():blank_lines+=1;continue
                key=(str(source),line_number)
                if key not in decisions:raise ValueError(f'missing decision for {source}:{line_number}')
                category=decisions[key];streams[category].write(raw);hashes[category].update(raw)
                counts[category]+=1;seen.add(key)
        unexpected=sorted(line for candidate,line in decisions if candidate==str(source) and (candidate,line) not in seen)
        if unexpected:raise ValueError(f'decisions reference missing lines in {source}: {unexpected[:10]}')
        for stream in streams.values():stream.flush();stream.close()
        streams.clear()
        for category,path in targets.items():temporaries[category].replace(path)
    finally:
        for stream in streams.values():stream.close()
        for path in temporaries.values():
            if path.exists():path.unlink()
    return {'source':str(source),'source_relative':str(relative),'records':sum(counts.values()),
            **counts,'blank_lines':blank_lines,'source_sha256':source_hash.hexdigest(),
            **{category+'_sha256':hashes[category].hexdigest() for category in CATEGORIES}}


def export_run(run,out,reports=None):
    run=Path(run).resolve();out=Path(out).resolve();reports=Path(reports).resolve() if reports else out.parent/'reports'
    manifest_path=run/'run-manifest.json'
    if not manifest_path.is_file():raise ValueError('run manifest does not exist: '+str(manifest_path))
    manifest=json.loads(manifest_path.read_text())
    plan_rows=[row for row in manifest['plan']['files'] if row['classification']=='gen']
    decisions=load_decisions(run);planned_sources={str(Path(row['source']).resolve()) for row in plan_rows}
    unknown=sorted({source for source,_ in decisions}-planned_sources)
    if unknown:raise ValueError('results reference sources outside run manifest: '+', '.join(unknown[:5]))
    rows=[]
    for plan_row in plan_rows:rows.append(export_source(plan_row,decisions,out))
    counts={category:sum(row[category] for row in rows) for category in CATEGORIES}
    result={'status':'complete','run':str(run),'output':str(out),'source_files':len(rows),
            'records':sum(counts.values()),'counts':counts,'completed_at':time.strftime('%Y-%m-%dT%H:%M:%S%z')}
    fields=['source','source_relative','records',*CATEGORIES,'blank_lines','source_sha256',
            *[category+'_sha256' for category in CATEGORIES]]
    atomic_csv(reports/'per_source_file.csv',fields,rows);save(reports/'final_summary.json',result)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',required=True);parser.add_argument('--out',required=True);parser.add_argument('--reports')
    args=parser.parse_args();print(json.dumps(export_run(args.run,args.out,args.reports),ensure_ascii=False))


if __name__=='__main__':main()

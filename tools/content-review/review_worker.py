"""One fresh interpreter and one conversation per scan/candidate evaluation."""
import json
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
from lite_engine import LiteTrial, validate_scan
from runtime import save
from service_tools import WebServices
from semantic_review import review_errors, group_errors


class Evaluation(LiteTrial):
    def __init__(self, spec):
        super().__init__(spec['out'], 'evaluation', spec['config'])
        self.spec = spec
        self.web = WebServices(spec['config']['web'], self.folder / 'web', spec.get('web_cache'))

    def broker(self, name, args):
        return self.web.invoke(name, args)

    def call(self, stage, messages, **kwargs):
        if stage == 'scan' and self.spec['stage'] == 'verify':
            # Frozen scanner output, not a new model call. Each worker sees only its candidate.
            scan = {'pages_read': [s['page'] for s in self.delivery['slides']],
                    'candidates': [self.spec['candidate']], 'omitted_risks': 'Candidate-only evaluation; see shared scan.'}
            return {'choices': [{'message': {'content': json.dumps(scan)}}]}
        return super().call(stage, messages, **kwargs)


def run(spec):
    started = time.time()
    trial = Evaluation(spec)
    if spec['stage'] == 'severity':
        from severity_review import assess
        result = assess(trial, spec['severity_payload'])
    elif spec['stage'] == 'deduplicate':
        result = group_errors(trial, spec['errors'])
    elif spec['stage'] == 'verify':
        result = trial.run()
        result['items'] = [i for i in result['items'] if i.get('id') == spec['candidate']['id']]
        if result['status'] == 'complete' and trial.interventions.get('semantic_review'):
            result = review_errors(trial, result)
            result['model_calls'] = trial.calls
            usage = {}
            for path in (trial.folder/'calls').glob('*.json'):
                for key, value in json.loads(path.read_text()).get('response', {}).get('usage', {}).items():
                    if isinstance(value, (int, float)): usage[key] = usage.get(key, 0) + value
            result['usage'] = usage
            save(trial.folder/'result.json', result)
    else:
        result = {'status': 'failed', 'items': []}
        try:
            messages = [{'role': 'system', 'content': (trial.out / 'lite_scan.txt').read_text()},
                        {'role': 'user', 'content': json.dumps({'slides': trial.delivery['slides']}, ensure_ascii=False)}]
            raw = trial.call('scan', messages)
            scan = json.loads(raw['choices'][0]['message']['content'])
            result.update(status='complete', candidates=validate_scan(scan, trial.delivery),
                          omitted_risks=scan.get('omitted_risks'))
        except Exception as exc:
            result['error'] = str(exc)
    result.update(pid=os.getpid(), stage=spec['stage'], elapsed=time.time()-started)
    save(Path(spec['out']) / 'result.json', result)


if __name__ == '__main__':
    spec = json.loads(Path(sys.argv[1]).read_text())
    run(spec)

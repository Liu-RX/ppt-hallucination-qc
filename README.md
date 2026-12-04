# PPT 与轨迹内容幻觉质检

独立的内容事实核验程序包，来自 39 服务器实际使用的 DeepSeek 内容质检组件。包含代码、提示词、配置模板、共享依赖和回归测试。支持 PPTX、从生成轨迹恢复的页面文案，以及归档 JSONL 批量处理。

处理主线：**准备内容与来源 → 候选扫描 → 独立检索核验 → 语义反证复核 → 严重度判定 → 逐条汇总与导出**。模型判决、内容恢复覆盖率和程序完成状态分别记录；缺证、截断、服务失败和未决结果保留状态。

## 环境与配置

Linux、Python 3.10+，运行和离线回归只依赖 Python 标准库。进程隔离与超时控制使用 POSIX 进程组，Windows 原生运行未通过验收；Windows 用户应在 Linux 服务器、容器或 WSL 中运行。无需安装原 PPT 生成/编辑质检仓库。联网运行需要兼容的模型、Serper 搜索与 Jina 网页读取服务；本包使用 DeepSeek thinking/tool 协议，其他服务需先验证兼容性。

```bash
git clone https://github.com/Liu-RX/ppt-hallucination-qc.git
cd ppt-hallucination-qc
python3 hallucination_qc.py test
cp tools/content-review/review_config.example.json /absolute/private/review.json
```

在私有配置中填写 `judge.base_url`、`judge.model`，以及搜索和网页读取服务 URL。模型 base URL 以 `/v1` 为例，客户端追加 `/chat/completions`；搜索与读取服务填写完整路径。密钥通过配置中指定的环境变量注入：

```bash
export QC_MODEL_KEY='由私有认证环境注入'
export QC_WEB_KEY='由私有认证环境注入'
```

不要提交密钥、私有配置、原始业务数据或运行结果。服务端点不能含用户名密码或鉴权 query。`--preflight` 只检查本地输入、配置与指纹，不请求网络；正式小样还须验证模型与工具服务。

## 检查 PPT

```bash
python3 hallucination_qc.py review \
  --config /absolute/private/review.json \
  --ppt /absolute/input/example.pptx \
  --out /absolute/runs/example --preflight

python3 hallucination_qc.py review \
  --config /absolute/private/review.json \
  --ppt /absolute/input/example.pptx \
  --out /absolute/runs/example

python3 hallucination_qc.py severity \
  --config /absolute/private/review.json \
  --report /absolute/runs/example/report.json \
  --delivery-root /absolute/runs/example/documents \
  --out /absolute/runs/example-severity --workers 4
```

`--ppt` 可重复；`--input-dir` 递归读取 PPTX。可用 `--manifest` 为每份文稿绑定来源材料。输入和配置相同的有效运行可加 `--resume`，指纹变化不能冒充同一运行。先以低并发小样验证，再按实际服务容量调高。

## 从轨迹恢复内容再核验

```bash
python3 hallucination_qc.py trace \
  --trace /absolute/input/session.jsonl --out /absolute/runs/prepared

python3 hallucination_qc.py review \
  --config /absolute/private/review.json \
  --manifest /absolute/runs/prepared/manifest.json \
  --out /absolute/runs/trace-review

python3 hallucination_qc.py severity \
  --config /absolute/private/review.json \
  --report /absolute/runs/trace-review/report.json \
  --delivery-root /absolute/runs/trace-review/documents \
  --out /absolute/runs/trace-severity --workers 4

python3 hallucination_qc.py trace \
  --prepared-report /absolute/runs/prepared/preparation_report.json \
  --review-report /absolute/runs/trace-review/report.json \
  --severity-report /absolute/runs/trace-severity/report.json \
  --out /absolute/runs/trace-decisions.json
```

支持 OpenClaw 原始会话和每行含 `messages` 的转换 JSONL。内容恢复采用静态解析，不执行轨迹中的 shell、Python 或生成器。先读 `preparation_report.json`，核对实际交付版本、原始来源与覆盖缺口。页面文案核验不能自动证明图片事实、视觉关系和未知后处理正确。

## 归档批量扫描与导出

```bash
python3 hallucination_qc.py archive plan \
  --batch /absolute/input/batch --out /absolute/runs/plan

python3 hallucination_qc.py archive run \
  --batch /absolute/input/batch \
  --config /absolute/private/review.json \
  --out /absolute/runs/archive --workers 4

python3 hallucination_qc.py archive status --out /absolute/runs/archive

python3 hallucination_qc.py export \
  --run /absolute/runs/archive --out /absolute/runs/filtered
```

也可使用 `--source-csv` 与 `--source-root` 明确冻结文件范围。全量完成且补齐程序失败项后再导出。导出保留 `retain`、`exclude`、`unresolved`、`not_applicable` 四类，校验源文件、原行与分类完整性，保留逐文件条数和 SHA256。`retain` 的解释须结合原始模型判决、来源覆盖与本批准入政策；不能把无告警解释为全文正确。

## 目录与验证

```text
hallucination_qc.py          统一命令入口
tools/content-review/       原生实现、Prompt、配置模板及回归测试
lib/judge.py                模型传输公共依赖
lib/trace_memory.py         任务记忆来源恢复
SOURCE_PROVENANCE.json      39 来源路径、提交和逐文件 SHA256
```

原生参数、输入协议、进程隔离、候选预算、续跑和输出解释见 [组件操作手册](tools/content-review/README.md)。源码来源见 [来源清单](SOURCE_PROVENANCE.json)，测试范围见 [验证记录](VALIDATION.md)。不把单独的幻觉检查通过表述为完整 PPT SFT 质检通过。

离线回归包含本地 HTTP 模拟服务，不消耗真实模型额度。它验证程序协议、静态恢复、证据门控、失败隔离、续跑和导出；真实模型及检索服务仍需由接收人在其私有环境做小样验收。

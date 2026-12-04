#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""judge.py —— 判官模型的统一客户端（OpenAI 兼容 /chat/completions）。

【为什么单独抽一层】
step2 和 step3 都要调模型，且都踩过同两个坑，抽出来只修一次：

坑① **reasoning token 会先吃掉 max_tokens。** 实测 max_tokens=400 时其中 380 是
     reasoning，content 只剩半句且 finish_reason=length。判分类任务要给到万级。
坑② **模型偶尔把 JSON 包在 ```json 里或前后加话。** 必须分层降级地抠 JSON，
     并且**解析失败要显式返回 None 让调用方留痕**，不能返回 {} 冒充空结果 ——
     那会让"判失败"伪装成"没有发现问题"。

【请求/响应留档（可选）】
默认**不**留档：一次全量 ~5,000 次调用，且 visual/scenario 两类的请求里嵌着 12 张
base64 渲染图（单张 ~1.5MB）—— 原样落盘是几十 GB，得不偿失。

开启方式：config 里给 `judge.log_dir`。开启后用 PPTAgent_3 的 `local_api_logger` 写 JSONL，
并做**图片脱敏**：把 `data:image/...;base64,...` 换成 `<image sha1=... bytes=...>`。
图片本来就在 `evidence_cache/<tid>/renders/` 里，日志里存指纹即可对回去，
既能完整复原"发了什么"，又不会把同一份图存两遍。
"""
import base64, hashlib, json, os, re, ssl, sys, time, urllib.request

# PPTAgent_3 的轻量 LLM 调用日志库（JSONL，无依赖）
# 可选的调用留档库（PPTAgent_3 的 local_api_logger）。没有它不影响跑流水线：
# 下面的 import 包在 try 里，失败只是不留档。要留档就把它的目录设进这个环境变量。
_LOGGER_SRC = os.environ.get("QC_API_LOGGER_SRC", "")
RE_DATA_URI = re.compile(r"data:image/[a-zA-Z]+;base64,([A-Za-z0-9+/=]+)")


def _redact_images(obj):
    """把请求体里的 base64 图片换成指纹引用，避免日志爆炸（见文件头）。"""
    if isinstance(obj, dict):
        return {k: _redact_images(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_images(x) for x in obj]
    if isinstance(obj, str):
        def rep(m):
            b = m.group(1)
            return (f"<image sha1={hashlib.sha1(b.encode()).hexdigest()[:16]} "
                    f"b64_bytes={len(b)}>")
        return RE_DATA_URI.sub(rep, obj)
    return obj


class Judge:
    def __init__(self, base_url, model, api_key, max_tokens=24000,
                 temperature=0, retries=3, timeout=900, log_dir=None, log_user="qc-pipeline",
                 enable_thinking=False, verify_ssl=True, no_proxy=False):
        self.base, self.model, self.key = base_url.rstrip("/"), model, api_key
        self.max_tokens, self.temperature = max_tokens, temperature
        self.retries, self.timeout = retries, timeout
        context = ssl.create_default_context() if verify_ssl else ssl._create_unverified_context()
        handlers = [urllib.request.HTTPSHandler(context=context)]
        if no_proxy:
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)
        # thinking 开着会先吃掉 max_tokens（本客户端文件头坑①），判分任务一律关。
        # Qwen 系列走 chat_template_kwargs；不认这个字段的服务端会忽略它，无副作用。
        self.enable_thinking = enable_thinking
        self.log_user = log_user
        self._logger = None
        if log_dir:
            if _LOGGER_SRC and _LOGGER_SRC not in sys.path:
                sys.path.insert(0, _LOGGER_SRC)
            try:
                from local_api_logger import APILogger      # noqa: E402
                self._logger = APILogger(log_dir=log_dir)
                print(f"[judge] 请求/响应留档 → {log_dir}（图片已脱敏为 sha1 引用）")
            except Exception as e:
                # 留档失败不能拖垮判分主流程，但必须出声，不能静默降级
                print(f"[judge][warn] local_api_logger 不可用，本次不留档: {e}", file=sys.stderr)

    def chat(self, messages, max_tokens=None):
        payload = {"model": self.model, "temperature": self.temperature,
                   "max_tokens": max_tokens or self.max_tokens, "messages": messages}
        if not self.enable_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        body = json.dumps(payload).encode()
        last = None
        for i in range(self.retries):
            try:
                req = urllib.request.Request(
                    f"{self.base}/chat/completions", data=body, method="POST",
                    headers={"Content-Type": "application/json",
                             "Authorization": f"Bearer {self.key}"})
                _t0 = time.time()
                with self._opener.open(req, timeout=self.timeout) as r:
                    d = json.load(r)
                self._log(payload, d, (time.time() - _t0) * 1000, "error" not in d)
                if "error" in d:
                    last = RuntimeError(str(d["error"])[:300])
                    time.sleep(3 * (i + 1)); continue
                ch = d["choices"][0]
                return {"content": (ch["message"].get("content")
                                    or ch["message"].get("reasoning_content") or ""),
                        "finish": ch.get("finish_reason"),
                        "usage": d.get("usage", {})}
            except Exception as e:
                last = e
                self._log(payload, {}, None, False, str(e)[:300])
                time.sleep(3 * (i + 1))
        raise RuntimeError(f"judge 调用失败: {last}")

    def _log(self, payload, resp, dur_ms, ok, err=None):
        if not self._logger:
            return
        try:
            self._logger.log_call(
                model=self.model, request_data=_redact_images(payload),
                response_data=resp, user=self.log_user,
                duration_ms=dur_ms, success=ok, error=err,
                metadata={"base_url": self.base})
        except Exception as e:
            print(f"[judge][warn] 留档失败: {e}", file=sys.stderr)

    @staticmethod
    def image_part(path):
        with open(path, "rb") as f:
            return {"type": "image_url", "image_url": {
                "url": "data:image/png;base64," + base64.b64encode(f.read()).decode()}}

    @staticmethod
    def parse_json(txt):
        """返回 dict 或 None。None 表示解析失败——调用方必须留痕，不得当空结果。"""
        if not txt:
            return None
        t = re.sub(r"<think>.*?</think>", "", txt, flags=re.S).strip()
        t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S)
        try:
            return json.loads(t)
        except Exception:
            pass
        i, j = t.find("{"), t.rfind("}")
        if i >= 0 and j > i:
            try:
                return json.loads(t[i:j + 1])
            except Exception:
                return None
        return None


def from_config(cfg):
    j = cfg["judge"]
    key = os.environ.get(j.get("api_key_env", "QC_JUDGE_API_KEY"), "")
    if not key:
        # 本地/内网 OpenAI 兼容服务通常不校验 key。缺失时用占位值继续，
        # 真需要 key 的网关会直接返回 401，比在这里提前退出更好定位。
        key = "EMPTY"
        print(f"[judge] 未设置 {j.get('api_key_env', 'QC_JUDGE_API_KEY')}，用占位 key 继续"
              f"（内网服务通常不校验；若网关需要 key 会返回 401）")
    return Judge(j["base_url"], j["model"], key,
                 max_tokens=j.get("max_tokens", 24000),
                 temperature=j.get("temperature", 0),
                 enable_thinking=bool(j.get("enable_thinking", False)),
                 retries=j.get("retries", 3),
                 timeout=j.get("timeout", 900),
                 verify_ssl=bool(j.get("verify_ssl", True)),
                 no_proxy=bool(j.get("no_proxy", False)),
                 log_dir=j.get("log_dir"))

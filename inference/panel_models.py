"""Read-only monitoring of administrator-configured local model servers."""
import argparse
from contextlib import closing
from dataclasses import dataclass
import hashlib
import http.client
import json
import math
from pathlib import Path
import re

import access
import settings as s

FILE = s.CONFIG / "models.json"


@dataclass(frozen=True)
class Model:
    key: str
    model: str
    port: int
    client: str = ""
    metrics: str = "none"
    credential: bool = False

    @property
    def address(self):
        return dict(base=f"http://127.0.0.1:{self.port}/v1", client=self.client)

    @property
    def history(self):
        # Reusing a short key for a different deployment must not join their counters.
        identity = f"{self.key}:{self.port}:{self.metrics}:{self.model}"
        return "history-" + hashlib.sha256(identity.encode()).hexdigest()[:24] + ".sqlite"

    def __post_init__(self):
        if (not isinstance(self.key, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,31}", self.key)
                or self.key == "native"):
            raise ValueError("无效的模型标识，native 为保留值")
        if not isinstance(self.model, str) or not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_./:-]{0,199}", self.model):
            raise ValueError("无效的模型 ID")
        if type(self.port) is not int or type(self.credential) is not bool or self.metrics not in ("none", "vllm"):
            raise ValueError("请核对 port、credential 和 metrics")
        access.validate(self.address)

    def headers(self, directory, admin):
        if not self.credential:
            return {}
        token = (directory / f"model-{self.key}.key").read_text().strip()
        if token == admin or not re.fullmatch(r"[a-zA-Z0-9._~+/-]{1,512}={0,2}", token):
            raise ValueError("请配置独立的服务凭据")
        return {"Authorization": "Bearer " + token}


def unique(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("JSON 中有重复字段")
    return result


def load(path):
    cfg = json.loads(path.read_text(), object_pairs_hook=unique)
    if not isinstance(cfg, dict) or set(cfg) != {"native", "models"} or type(cfg["native"]) is not bool:
        raise ValueError("请明确配置 native 和 models")
    items = cfg["models"]
    if not isinstance(items, list) or len(items) > 16 or not (items or cfg["native"]):
        raise ValueError("至少保留一个模型，附加模型最多 16 个")
    try:
        models = [Model(**item) for item in items]
    except TypeError:
        raise ValueError("请核对模型字段，禁止在配置中填写密钥") from None
    if len({m.key for m in models}) != len(models) or len({(m.port, m.model) for m in models}) != len(models):
        raise ValueError("模型标识和端口与模型 ID 的组合均须唯一")
    return cfg["native"], models


def read(port, path, headers, limit):
    # No proxies, redirects, client-specified hosts or model IDs in requests.
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)) as conn:
        conn.request("GET", path, headers=headers)
        res = conn.getresponse()
        if res.status in (401, 403):
            raise PermissionError
        if res.status != 200:
            raise ValueError
        data = res.read(limit + 1)
        if len(data) > limit:
            raise ValueError
        return data.decode("utf-8")


COUNTERS = {
    "vllm:prompt_tokens_total": "prefill_tokens_total",
    "vllm:generation_tokens_total": "generated_tokens_total",
    "vllm:num_requests_running": "active_requests",
    "vllm:num_requests_waiting": "pending_requests",
}


def vllm(text, model):
    """Ignore unlabelled and other models' series, even on single-model ports."""
    values = {}
    selected = re.compile(r'(?:^|,)\s*model_name="' + re.escape(model) + r'"(?:,|$)')
    for line in text.splitlines():
        name, _, tail = line.partition("{")
        if name not in COUNTERS:
            continue
        labels, _, raw = tail.partition("}")
        if not selected.search(labels):
            continue
        fields = raw.split(maxsplit=2)
        if not 1 <= len(fields) <= 2:
            continue
        try:
            number = float(fields[0])
        except ValueError:
            continue
        if math.isfinite(number) and 0 <= number < 2**63 and number.is_integer():
            key = COUNTERS[name]
            values[key] = values.get(key, 0) + int(number)
    return values


def probe(target, headers):
    """Return only availability, a fixed diagnostic and allowlisted numeric data."""
    errors = (OSError, http.client.HTTPException, ValueError, RecursionError)
    try:
        info = json.loads(read(target.port, "/v1/models", headers, 256 * 1024))
        ids = info.get("data") if isinstance(info, dict) else None
        if not isinstance(ids, list):
            raise ValueError
        if not any(isinstance(item, dict) and item.get("id") == target.model for item in ids):
            return False, "模型列表中未找到配置的 ID", {}
    except PermissionError:
        return False, "模型服务鉴权失败", {}
    except errors:
        return False, "无法读取本机模型列表", {}
    if target.metrics == "none":
        return True, "模型 ID 已核对", {}
    try:
        values = vllm(read(target.port, "/metrics", headers, 2 * 1024 * 1024), target.model)
    except errors:
        return True, "模型 ID 已核对，指标暂不可用", {}
    if not {"generated_tokens_total", "prefill_tokens_total"} <= values.keys():
        return True, "模型 ID 已核对，缺少匹配的吞吐指标", values
    return True, "模型 ID 和指标已核对", values


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="离线校验模型清单，不读取凭据或访问服务")
    parser.add_argument("file", type=Path)
    native, models = load(parser.parse_args().file)
    print(f"清单有效，原生模型 {int(native)} 个，只读模型 {len(models)} 个")

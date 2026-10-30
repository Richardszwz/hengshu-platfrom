"""一次性容器内执行：列挂载点下的模型目录。用法：python3 -m app.scripts.ls_models /m
输出 JSON 行：[{name, size_mb, complete}]
complete：含 config.json / params.json（HF/Mistral）或 model_index.json（diffusers）
或任一 .gguf/.safetensors 权重文件才算可用。
"""
import json
import os
import sys


def is_complete(p: str) -> bool:
    files = [x for _, _, xs in os.walk(p) for x in xs]
    return ("config.json" in files or "params.json" in files or "model_index.json" in files
            or any(f.endswith((".gguf", ".safetensors")) for f in files))


def main() -> None:
    d = sys.argv[1]
    out = []
    for n in sorted(os.listdir(d)):
        p = os.path.join(d, n)
        if not os.path.isdir(p):
            continue
        size = sum(os.path.getsize(os.path.join(r, f))
                   for r, _, fs in os.walk(p) for f in fs)
        out.append({"name": n, "size_mb": round(size / 2**20), "complete": is_complete(p)})
    print(json.dumps(out))


if __name__ == "__main__":
    main()

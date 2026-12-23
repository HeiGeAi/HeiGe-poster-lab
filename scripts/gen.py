#!/usr/bin/env python3
"""HeiGe-poster-lab 生图脚本 - 走任意 OpenAI 兼容图像生成 API。

本脚本是 naked-eye posters skill 的「第三方 API 生图引擎」。
它复刻了 heige-image 的 gen.py 链路，但使用独立的命名空间配置：
  - 配置文件: ~/.HeiGe-poster-lab/config.json
  - 环境变量: HEIGE_POSTER_LAB_BASE_URL / API_KEY / MODEL
  - 命令行参数: --base-url / --api-key / model

如果本 skill 没有独立配置，会自动 fallback 读取 ~/.heige-image/config.json，
方便已经配过 heige-image 的用户直接复用。

用法:
    # 规格文件出图（主推）
    python scripts/gen.py --spec prompts/01-主题.md [-ar 16:9] [-o outimage/01.png]

    # 临时直给提示词
    python scripts/gen.py --prompt "完整英文 prompt" [-ar 16:9] -o outimage/x.png

    # 并发批量
    python scripts/gen.py --batch tasks.json [--workers 2] [--max-n 6]
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import math
import os
import re
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    import httpx
except ImportError:
    print("错误: 需要 httpx 库，请执行: pip install httpx", file=sys.stderr)
    sys.exit(1)

try:
    from .image_output import (
        ImageResponseError,
        OutputPathError,
        atomic_write_image,
        decode_base64_image,
        download_image_bytes,
        validate_image_bytes,
        validate_image_response,
        validate_download_url,
        validate_output_path,
        preflight_batch_outputs,
        RETRYABLE_STATUS_CODES,
        unknown_outcome,
        validate_request,
    )
except ImportError:
    from image_output import (
        ImageResponseError,
        OutputPathError,
        atomic_write_image,
        decode_base64_image,
        download_image_bytes,
        validate_image_bytes,
        validate_image_response,
        validate_download_url,
        validate_output_path,
        preflight_batch_outputs,
        RETRYABLE_STATUS_CODES,
        unknown_outcome,
        validate_request,
    )

# ---------------------------------------------------------------------------
# 渠道配置（通用：对接任意 OpenAI 兼容图像生成 API）
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-image-2"

# 本 skill 的独立配置
CONFIG_DIR = Path.home() / ".HeiGe-poster-lab"
CONFIG_FILE = CONFIG_DIR / "config.json"

# 复用 heige-image 配置作为 fallback
HEIGE_CONFIG_FILE = Path.home() / ".heige-image" / "config.json"

# 默认输出目录锚到脚本所在工程的 outimage/
OUTPUT_DIR = Path(__file__).resolve().parent.parent / "outimage"

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VALID_ASPECT_RATIOS = [
    "1:1", "16:9", "9:16", "4:3", "3:4",
    "3:2", "2:3", "21:9", "5:4", "4:5",
    "2.35:1",
]

ASPECT_SIZE_MAP = {
    "1:1": "1024x1024",
    "2.35:1": "1536x1024",
    "16:9": "1536x1024",
    "9:16": "1024x1536",
    "4:3": "1536x1024",
    "3:4": "1024x1536",
    "3:2": "1536x1024",
    "2:3": "1024x1536",
    "21:9": "1536x1024",
    "5:4": "1536x1024",
    "4:5": "1024x1536",
}

TIMEOUT_SECONDS = 600
DEFAULT_MAX_N = 6

_print_lock = threading.Lock()


def _safe_print(msg, *, file=None):
    with _print_lock:
        print(msg, file=file or sys.stdout, flush=True)

def _resolve_size(aspect_ratio: str, tag: str = "") -> str:
    """把宽高比映射到 API 三档物理尺寸；近似映射时显式提示，不静默误导。"""
    size = ASPECT_SIZE_MAP.get(aspect_ratio, "1024x1024")
    w, h = (int(x) for x in size.split("x"))
    g = math.gcd(w, h)
    actual = f"{w // g}:{h // g}"
    try:
        a, b = (float(x) for x in aspect_ratio.split(":"))
        mismatch = abs(a / b - w / h) > 1e-6
    except (ValueError, ZeroDivisionError):
        mismatch = True
    if mismatch:
        _safe_print(
            f"{tag} 提示: 宽高比 {aspect_ratio} 超出 API 三档物理尺寸"
            "（1024x1024 / 1536x1024 / 1024x1536），"
            f"近似映射为 {actual}（{size}）"
        )
    return size



# ---------------------------------------------------------------------------
# API 配置管理（base_url / api_key / model）
# ---------------------------------------------------------------------------

def _load_config(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            print(
                f"警告: 配置文件 {path} 权限 {mode:03o} 过宽，同机其他用户可读 API key，"
                f"建议执行: chmod 600 {path}",
                file=sys.stderr,
            )
    except OSError:
        pass
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return {}


def _load_self_config() -> dict:
    return _load_config(CONFIG_FILE)


def _load_fallback_config() -> dict:
    """未独立配置时，fallback 到 heige-image 的配置，避免重复填 key。"""
    return _load_config(HEIGE_CONFIG_FILE)


def _provider_values(cli_base=None, cli_key=None, cli_model=None, config=None):
    """Select one provider family; never borrow credentials across providers."""
    config = _load_self_config() if config is None else config
    fields = ("base_url", "api_key", "model")

    def first_value(*values):
        return next((value.strip() for value in values if isinstance(value, str) and value.strip()), "")

    own = [first_value(cli, os.environ.get("HEIGE_POSTER_LAB_" + field.upper()), config.get(field))
           for cli, field in zip((cli_base, cli_key, cli_model), fields)]
    if not any(own):
        fallback = _load_fallback_config()
        own = [first_value(os.environ.get("HEIGE_IMAGE_" + field.upper()), fallback.get(field))
               for field in fields]
    base, key, model = own
    return (base or DEFAULT_BASE_URL).rstrip("/"), key, model or DEFAULT_MODEL


def resolve_provider(cli_base=None, cli_key=None, cli_model=None, config=None):
    values = _provider_values(cli_base, cli_key, cli_model, config)
    if not values[1]:
        print("错误: 所选服务缺少 API Key，请配置 HEIGE_POSTER_LAB_API_KEY 或 --api-key", file=sys.stderr)
        sys.exit(1)
    return values


def resolve_api_key(cli_key: str | None = None, config: dict | None = None) -> str:
    return resolve_provider(cli_key=cli_key, config=config)[1]


def resolve_base_url(cli_base_url: str | None = None, config: dict | None = None) -> str:
    return _provider_values(cli_base=cli_base_url, config=config)[0]


def resolve_model(cli_model: str | None = None, config: dict | None = None) -> str:
    return _provider_values(cli_model=cli_model, config=config)[2]


# ---------------------------------------------------------------------------
# 规格文件解析
# ---------------------------------------------------------------------------

_FINAL_PROMPT_HEADING = re.compile(
    r"^\s*#{1,6}\s*最终[\s　]*(?:prompt|提示词)\b.*$",
    re.IGNORECASE | re.MULTILINE,
)

_FENCED_BLOCK = re.compile(r"```[a-zA-Z0-9_-]*\n(.*?)```", re.DOTALL)


def _extract_aspect_from_spec(text: str) -> str | None:
    m = re.search(
        r"(?:比例|宽高比|aspect[\s_-]*ratio)\s*[:：]\s*([0-9]+(?:\.[0-9]+)?\s*[:：]\s*[0-9]+(?:\.[0-9]+)?)",
        text,
        re.IGNORECASE,
    )
    if not m:
        return None
    ratio = re.sub(r"\s+", "", m.group(1)).replace("：", ":")
    if ratio not in VALID_ASPECT_RATIOS:
        print(
            f"警告: 规格声明的比例 {ratio} 不在支持列表（{', '.join(VALID_ASPECT_RATIOS)}），"
            "回退为默认 1:1。",
            file=sys.stderr,
        )
        return None
    return ratio


def parse_spec(spec_path: str) -> dict:
    path = Path(spec_path)
    if not path.exists():
        print(f"错误: 规格文件不存在: {path}", file=sys.stderr)
        sys.exit(1)

    text = path.read_text(encoding="utf-8")

    heading = _FINAL_PROMPT_HEADING.search(text)
    if not heading:
        print(
            f"错误: 规格文件 {path} 里没找到「最终 Prompt」小标题。\n"
            "  请在规格里写一个『## 最终 Prompt』小标题，其下放一个 ``` 代码块装最终提示词。",
            file=sys.stderr,
        )
        sys.exit(1)

    after = text[heading.end():]
    block = _FENCED_BLOCK.search(after)
    if not block:
        print(
            f"错误: 规格文件 {path} 的「最终 Prompt」小标题下没找到 ``` 围栏代码块。",
            file=sys.stderr,
        )
        sys.exit(1)

    prompt = block.group(1).strip()
    if not prompt:
        print(f"错误: 规格文件 {path} 的最终 Prompt 代码块是空的。", file=sys.stderr)
        sys.exit(1)

    return {"prompt": prompt, "aspect_ratio": _extract_aspect_from_spec(text)}


def _spec_default_output(spec_path: str) -> str:
    stem = Path(spec_path).stem
    return str(OUTPUT_DIR / f"{stem}.png")


# ---------------------------------------------------------------------------
# 请求与核心生成逻辑
# ---------------------------------------------------------------------------

def _request_once(payload: dict, timeout: int, api_key: str, base_url: str) -> httpx.Response:
    url = f"{base_url}/images/generations"
    with httpx.Client(timeout=timeout) as client:
        return client.post(
            url,
            json=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )


def _generate_core(
    prompt: str,
    api_key: str,
    base_url: str,
    model: str,
    aspect_ratio: str = "1:1",
    output_path: str | None = None,
    max_retries: int = 3,
    task_label: str = "",
) -> dict:
    tag = f"[HeiGe-poster-lab{' ' + task_label if task_label else ''}]"
    try:
        validate_request(prompt, aspect_ratio, VALID_ASPECT_RATIOS)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    if output_path is None:
        output_path = str(OUTPUT_DIR / "output.png")
    try:
        output_path = str(validate_output_path(output_path))
    except (OSError, OutputPathError) as e:
        return {"success": False, "error": f"输出路径校验失败: {e}"}
    resolved_size = _resolve_size(aspect_ratio, tag)

    payload = {
        "model": model,
        "prompt": prompt,
        "size": resolved_size,
        "n": 1,
    }

    _safe_print(f"{tag} 正在生成图片...")
    _safe_print(f"{tag}   宽高比: {aspect_ratio} -> {resolved_size} | 超时: {TIMEOUT_SECONDS}s")

    resp = None
    last_error = None
    elapsed = 0.0

    for attempt in range(max_retries + 1):
        if attempt > 0:
            delay = min(2 ** attempt, 60)
            _safe_print(f"{tag} 第 {attempt}/{max_retries} 次重试，等待 {delay}s ...")
            time.sleep(delay)

        _safe_print(f"{tag} 发送请求 (attempt {attempt + 1})")

        t0 = time.time()
        try:
            resp = _request_once(payload, TIMEOUT_SECONDS, api_key, base_url)
        except (httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ConnectError) as error:
            last_error = f"未能建立连接（{type(error).__name__}）"
            _safe_print(f"{tag} {last_error}", file=sys.stderr)
            continue
        except httpx.HTTPError as error:
            return unknown_outcome(type(error).__name__)

        elapsed = time.time() - t0

        if resp.status_code == 200:
            _safe_print(f"{tag} API 响应成功，耗时 {elapsed:.1f}s")
            break

        if resp.status_code in {500, 502, 504}:
            return unknown_outcome(f"HTTP {resp.status_code}", resp)

        if resp.status_code in RETRYABLE_STATUS_CODES and attempt < max_retries:
            try:
                err_body = resp.json()
                err_msg = err_body.get("error", {}).get("message", resp.text[:200])
            except Exception:
                err_msg = resp.text[:200]
            last_error = f"HTTP {resp.status_code}: {err_msg}"
            _safe_print(f"{tag} 收到 {resp.status_code}，将重试", file=sys.stderr)
            continue

        try:
            err_detail = json.dumps(resp.json(), indent=2, ensure_ascii=False)[:500]
        except Exception:
            err_detail = resp.text[:500]
        return {"success": False, "error": f"HTTP {resp.status_code}: {err_detail}"}
    else:
        return {"success": False, "error": f"重试 {max_retries} 次仍然失败。最后错误: {last_error}"}

    try:
        data = resp.json()
    except ValueError:
        return {"success": False, "error": "API 响应体不是有效 JSON"}
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return {"success": False, "error": "API 响应缺少有效的 data 列表"}
    image_url = items[0].get("url")
    b64_data = items[0].get("b64_json")
    if ((image_url is not None and not isinstance(image_url, str))
            or (b64_data is not None and not isinstance(b64_data, str))):
        return {"success": False, "error": "API 图片字段必须是字符串"}
    image_url = image_url.strip() if isinstance(image_url, str) else ""
    b64_data = b64_data.strip() if isinstance(b64_data, str) else ""

    if image_url:
        try:
            validate_download_url(image_url)
            _safe_print(f"{tag} 下载图片...")
            image_bytes = download_image_bytes(image_url, timeout=60)
        except httpx.HTTPStatusError as e:
            return {"success": False, "error": f"图片下载失败: HTTP {e.response.status_code}"}
        except (httpx.RequestError, httpx.InvalidURL) as e:
            return {"success": False, "error": f"图片下载失败: {type(e).__name__}"}
        except ImageResponseError as e:
            return {"success": False, "error": f"图片下载校验失败: {e}"}
    elif b64_data:
        _safe_print(f"{tag} 解码 base64 图片...")
        try:
            image_bytes = decode_base64_image(b64_data)
        except (binascii.Error, ValueError, ImageResponseError) as e:
            return {"success": False, "error": f"base64 图片校验失败: {e}"}
    else:
        return {"success": False, "error": "API 响应中未找到图片数据"}

    try:
        out = atomic_write_image(output_path, image_bytes)
    except (OSError, OutputPathError, ImageResponseError) as e:
        return {"success": False, "error": f"图片写入失败: {e}"}

    size_kb = len(image_bytes) / 1024
    _safe_print(f"{tag} 生成完成，大小 {size_kb:.0f}KB -> {out}")

    return {
        "success": True,
        "path": str(out),
        "size_kb": round(size_kb, 1),
        "elapsed": round(elapsed, 1),
    }


def generate(
    prompt: str,
    api_key: str,
    base_url: str,
    model: str,
    aspect_ratio: str = "1:1",
    output_path: str | None = None,
    max_retries: int = 3,
) -> str:
    result = _generate_core(
        prompt=prompt,
        api_key=api_key,
        base_url=base_url,
        model=model,
        aspect_ratio=aspect_ratio,
        output_path=output_path,
        max_retries=max_retries,
    )
    if not result["success"]:
        print(f"错误: {result['error']}", file=sys.stderr)
        sys.exit(1)
    return result["path"]


def generate_batch(
    tasks: list,
    api_key: str,
    base_url: str,
    model: str,
    workers: int = 0,
    max_retries: int = 3,
) -> list:
    try:
        tasks = preflight_batch_outputs(tasks)
    except (OSError, ValueError, TypeError) as exc:
        return [{"success": False, "index": i, "error": f"批量输出校验失败: {exc}"}
                for i in range(len(tasks))]
    for index, task in enumerate(tasks, start=1):
        try:
            validate_request(task.get("prompt"), task.get("aspect_ratio", "1:1"), VALID_ASPECT_RATIOS)
        except (OSError, ValueError) as exc:
            return [{"success": False, "index": i, "error": f"任务 #{index} 参数校验失败: {exc}"}
                    for i in range(len(tasks))]
    num_tasks = len(tasks)

    if workers <= 0:
        workers = min(num_tasks, 2)
    workers = max(1, min(workers, num_tasks))

    print(f"[HeiGe-poster-lab 批量] 共 {num_tasks} 个任务，并发数: {workers}")

    t_start = time.time()
    results = [None] * num_tasks

    def _run_task(index: int, task: dict) -> tuple:
        result = _generate_core(
            prompt=task["prompt"],
            api_key=api_key,
            base_url=base_url,
            model=model,
            aspect_ratio=task.get("aspect_ratio", "1:1"),
            output_path=task["output"],
            max_retries=max_retries,
            task_label=f"#{index + 1}",
        )
        result["index"] = index
        return index, result

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_run_task, i, t): i
            for i, t in enumerate(tasks)
        }
        for future in as_completed(futures):
            idx = futures[future]
            try:
                _, result = future.result()
            except Exception as exc:
                result = {"success": False, "index": idx, "error": f"任务异常: {exc}"}
            results[idx] = result
            status = "OK" if result["success"] else "FAIL"
            _safe_print(f"[HeiGe-poster-lab 批量] 任务 #{idx + 1} {status}")

    t_total = time.time() - t_start
    ok = sum(1 for r in results if r and r["success"])
    print(f"\n[HeiGe-poster-lab 批量] 全部完成: {ok}/{num_tasks} 成功，总耗时 {t_total:.1f}s")

    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="HeiGe-poster-lab - 走任意 OpenAI 兼容图像 API 的生图脚本",
    )

    parser.add_argument(
        "--base-url", default=None,
        help="API 基址（优先级 CLI > 环境变量 HEIGE_POSTER_LAB_BASE_URL > 配置文件 > 默认）",
    )
    parser.add_argument(
        "--api-key", default=None,
        help="API Key（优先级 CLI > 环境变量 HEIGE_POSTER_LAB_API_KEY > 配置文件）",
    )
    parser.add_argument(
        "--model", default=None,
        help="模型名（优先级 CLI > 环境变量 HEIGE_POSTER_LAB_MODEL > 配置文件 > 默认 gpt-image-2）",
    )

    parser.add_argument(
        "--spec", default=None, metavar="MD_FILE",
        help="规格文件路径 prompts/NN-主题.md，从中提取「最终 Prompt」出图（主推）",
    )
    parser.add_argument(
        "--prompt", "-p", default=None,
        help="临时直接给提示词出图（不落规格，不推荐常用）",
    )
    parser.add_argument(
        "--batch", "-b", default=None, metavar="JSON_FILE",
        help="批量任务 JSON 文件路径（与 --spec / --prompt 互斥）",
    )

    parser.add_argument(
        "--aspect-ratio", "-ar", default=None,
        choices=VALID_ASPECT_RATIOS,
        help="宽高比（默认 1:1；--spec 模式下若规格里写了比例则以命令行为优先覆盖）",
    )
    parser.add_argument(
        "--output", "-o", default=None,
        help="输出文件路径（--spec 模式默认 outimage/同名.png，--prompt 模式默认 outimage/output.png）",
    )

    parser.add_argument(
        "--workers", "-w", type=int, default=0,
        help="批量并发 worker 数（默认: 自动）",
    )

    parser.add_argument(
        "--retry", "-r", type=int, default=3,
        choices=range(0, 11), metavar="0-10",
        help="连接建立失败、连接池等待超时或收到 HTTP 429、503 时的最大重试次数（默认: 3）",
    )

    parser.add_argument(
        "--max-n", type=int, default=DEFAULT_MAX_N, metavar="N",
        help=f"成本护栏：单次最多出几张，超了直接拦（默认: {DEFAULT_MAX_N}）",
    )

    args = parser.parse_args()

    modes = [bool(args.spec), bool(args.prompt), bool(args.batch)]
    if sum(modes) > 1:
        parser.error("--spec / --prompt / --batch 三者只能选一个")
    if sum(modes) == 0:
        parser.error("必须指定 --spec（规格文件）、--prompt（临时提示词）或 --batch（批量）之一")

    if args.max_n <= 0:
        parser.error("--max-n 必须是正整数")

    config = _load_self_config()
    base_url, api_key, model = resolve_provider(args.base_url, args.api_key, args.model, config)

    if args.batch:
        batch_path = Path(args.batch)
        if not batch_path.exists():
            print(f"错误: 批量任务文件不存在: {batch_path}", file=sys.stderr)
            sys.exit(1)

        try:
            tasks = json.loads(batch_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
            print(f"错误: 解析批量任务文件失败: {e}", file=sys.stderr)
            sys.exit(1)

        if not isinstance(tasks, list) or not tasks:
            print("错误: 批量任务文件必须是非空 JSON 数组", file=sys.stderr)
            sys.exit(1)

        if len(tasks) > args.max_n:
            print(
                f"错误: 批量任务 {len(tasks)} 张超过成本护栏上限 --max-n={args.max_n}。\n"
                "  要么拆批，要么显式调高 --max-n（明确知道在烧多少钱再调）。",
                file=sys.stderr,
            )
            sys.exit(1)

        for i, t in enumerate(tasks):
            if not isinstance(t, dict):
                print(f"错误: 任务 #{i + 1} 必须是 JSON 对象", file=sys.stderr)
                sys.exit(1)
            if "prompt" not in t or "output" not in t:
                print(f"错误: 任务 #{i + 1} 缺少必填字段 prompt 或 output", file=sys.stderr)
                sys.exit(1)
            for field in ("prompt", "output"):
                if not isinstance(t[field], str) or not t[field].strip():
                    print(f"错误: 任务 #{i + 1} 的 '{field}' 必须是非空字符串", file=sys.stderr)
                    sys.exit(1)
            ar = t.get("aspect_ratio")
            if ar is not None and ar not in VALID_ASPECT_RATIOS:
                print(
                    f"错误: 任务 #{i + 1} 的 aspect_ratio 非法: {ar!r}，"
                    f"可选值: {', '.join(VALID_ASPECT_RATIOS)}",
                    file=sys.stderr,
                )
                sys.exit(1)

        results = generate_batch(
            tasks=tasks,
            api_key=api_key,
            base_url=base_url,
            model=model,
            workers=args.workers,
            max_retries=args.retry,
        )

        print("\n" + json.dumps(results, indent=2, ensure_ascii=False))

        if any(not r["success"] for r in results if r):
            sys.exit(1)
        return

    if args.spec:
        spec = parse_spec(args.spec)
        prompt = spec["prompt"]
        aspect_ratio = args.aspect_ratio or spec["aspect_ratio"] or "1:1"
        output_path = args.output or _spec_default_output(args.spec)
        print(f"[HeiGe-poster-lab] 规格驱动: {args.spec} | 宽高比 {aspect_ratio} | 输出 {output_path}")
    else:
        prompt = args.prompt
        aspect_ratio = args.aspect_ratio or "1:1"
        output_path = args.output or str(OUTPUT_DIR / "output.png")

    generate(
        prompt=prompt,
        api_key=api_key,
        base_url=base_url,
        model=model,
        aspect_ratio=aspect_ratio,
        output_path=output_path,
        max_retries=args.retry,
    )


if __name__ == "__main__":
    main()

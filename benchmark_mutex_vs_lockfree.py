#!/usr/bin/env python3
"""Benchmark MetaSSR mutex map vs lockfree map by commit."""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SCENARIOS = [
    ("Light", 1, 10, 5),
    ("Medium", 4, 50, 5),
    ("Heavy", 8, 200, 5),
    ("Stress", 12, 500, 5),
]


def run(cmd, cwd=None, env=None, check=True, capture_output=True):
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        check=check,
        text=True,
        capture_output=capture_output,
    )


def check_deps():
    missing = []
    for dep in ["git", "cargo", "npm", "wrk", "curl"]:
        if shutil.which(dep) is None:
            missing.append(dep)
    if missing:
        print(f"Missing dependencies: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)


def parse_latency_ms(s):
    match = re.match(r"([\d.]+)(\w+)", s or "")
    if not match:
        return 0.0
    value = float(match.group(1))
    unit = match.group(2).lower()
    if unit == "us":
        return value / 1000.0
    if unit == "ms":
        return value
    if unit == "s":
        return value * 1000.0
    return value


def parse_wrk_output(output):
    result = {
        "rps": 0.0,
        "latency": "0ms",
        "latency_ms": 0.0,
        "p99": "0ms",
        "p99_ms": 0.0,
        "requests": 0,
        "errors": 0,
    }
    m = re.search(r"Requests/sec:\s+([\d.]+)", output)
    if m:
        result["rps"] = float(m.group(1))
    m = re.search(r"Latency\s+([\d.]+\w+)", output)
    if m:
        result["latency"] = m.group(1)
        result["latency_ms"] = parse_latency_ms(m.group(1))
    m = re.search(r"99%\s+([\d.]+\w+)", output)
    if m:
        result["p99"] = m.group(1)
        result["p99_ms"] = parse_latency_ms(m.group(1))
    m = re.search(r"(\d+)\s+requests in", output)
    if m:
        result["requests"] = int(m.group(1))
    m = re.search(r"Socket errors:.*?(\d+)", output)
    if m:
        result["errors"] = int(m.group(1))
    return result


def wait_for_server(url, timeout=60):
    for _ in range(timeout):
        r = subprocess.run(["curl", "-fsS", "--max-time", "2", url], capture_output=True)
        if r.returncode == 0:
            return True
        time.sleep(1)
    return False


def assert_api_response(url):
    r = subprocess.run(["curl", "-fsS", "--max-time", "5", url], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"Benchmark URL failed: {url}\n{r.stderr}")
    if '"ok":true' not in r.stdout.replace(" ", ""):
        raise RuntimeError(f"Benchmark URL did not return API payload: {url}\n{r.stdout[:500]}")


def benchmark_url(url):
    results = []
    for name, threads, conns, duration in SCENARIOS:
        cmd = ["wrk", f"-t{threads}", f"-c{conns}", f"-d{duration}s", "--latency", url]
        wrk = run(cmd)
        metrics = parse_wrk_output(wrk.stdout + wrk.stderr)
        results.append(
            {
                "name": name,
                "threads": threads,
                "connections": conns,
                "duration": duration,
                **metrics,
            }
        )
    return results


def prepare_worktree(repo, commit, temp_root):
    short = run(["git", "-C", str(repo), "rev-parse", "--short", commit]).stdout.strip()
    worktree_dir = temp_root / f"metassr-{short}-{int(time.time())}"
    run(["git", "-C", str(repo), "worktree", "add", "--detach", str(worktree_dir), commit])
    return worktree_dir, short


def clean_app_outputs(app_dir):
    for name in ["dist", ".metassr"]:
        path = app_dir / name
        if path.exists():
            shutil.rmtree(path)


def benchmark_commit(repo, app_dir, commit, port, path, temp_root):
    worktree = None
    server = None
    log_file = None
    bin_dir = temp_root / f"bin-{int(time.time())}"
    bin_dir.mkdir(parents=True, exist_ok=True)

    try:
        worktree, short = prepare_worktree(repo, commit, temp_root)
        print(f"Building commit {commit} ({short})...")
        run(["cargo", "build", "--release"], cwd=worktree, capture_output=False)

        metassr_bin = worktree / "target" / "release" / "metassr"
        if not metassr_bin.exists():
            raise RuntimeError(f"metassr binary not found at {metassr_bin}")

        link_path = bin_dir / "metassr"
        if link_path.exists() or link_path.is_symlink():
            link_path.unlink()
        link_path.symlink_to(metassr_bin)

        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

        clean_app_outputs(app_dir)

        print(f"Building app for {short}...")
        run(["npm", "run", "build"], cwd=app_dir, env=env)

        print(f"Starting server on :{port} for {short}...")
        server_log = temp_root / f"server-{short}.log"
        log_file = open(server_log, "w")
        server = subprocess.Popen(
            ["metassr", "run", "--port", str(port)],
            cwd=app_dir,
            env=env,
            stdout=log_file,
            stderr=log_file,
        )

        url = f"http://127.0.0.1:{port}{path}"
        if not wait_for_server(url):
            log_file.flush()
            log_file.close()
            log_tail = ""
            try:
                log_tail = "\n".join(server_log.read_text().splitlines()[-40:])
            except Exception:
                pass
            raise RuntimeError(
                f"Server did not start for commit {commit}. Last logs:\n{log_tail}"
            )

        for _ in range(3):
            subprocess.run(["curl", "-s", url], capture_output=True)
        assert_api_response(url)

        print(f"Running wrk scenarios for {short}...")
        tests = benchmark_url(url)
        return {
            "commit": commit,
            "short": short,
            "url": url,
            "tests": tests,
        }
    finally:
        if server and server.poll() is None:
            server.send_signal(signal.SIGTERM)
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
        if log_file:
            log_file.close()
        if worktree is not None:
            subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree)])


def summarize(old_result, new_result):
    rows = []
    for old_test, new_test in zip(old_result["tests"], new_result["tests"]):
        rps_pct = ((new_test["rps"] - old_test["rps"]) / old_test["rps"] * 100.0) if old_test["rps"] else 0.0
        p99_pct = ((new_test["p99_ms"] - old_test["p99_ms"]) / old_test["p99_ms"] * 100.0) if old_test["p99_ms"] else 0.0
        rows.append(
            {
                "scenario": old_test["name"],
                "old_rps": old_test["rps"],
                "new_rps": new_test["rps"],
                "rps_pct": rps_pct,
                "old_p99_ms": old_test["p99_ms"],
                "new_p99_ms": new_test["p99_ms"],
                "p99_pct": p99_pct,
                "old_errors": old_test["errors"],
                "new_errors": new_test["errors"],
            }
        )
    return rows


def write_report(output_dir, old_result, new_result, summary_rows):
    output_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "timestamp": datetime.now().isoformat(),
        "url": old_result["url"],
        "mutex_commit": old_result["commit"],
        "lockfree_commit": new_result["commit"],
        "mutex": old_result,
        "lockfree": new_result,
        "summary": summary_rows,
    }
    (output_dir / "results.json").write_text(json.dumps(data, indent=2))

    lines = [
        "# MetaSSR Mutex vs Lockfree Benchmark",
        "",
        f"- Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- URL: `{old_result['url']}`",
        f"- Mutex commit: `{old_result['commit']}` ({old_result['short']})",
        f"- Lockfree commit: `{new_result['commit']}` ({new_result['short']})",
        "",
        "| Scenario | Mutex RPS | Lockfree RPS | RPS Delta | Mutex P99 (ms) | Lockfree P99 (ms) | P99 Delta | Errors (M/L) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in summary_rows:
        lines.append(
            f"| {row['scenario']} | {row['old_rps']:.0f} | {row['new_rps']:.0f} | {row['rps_pct']:+.2f}% | "
            f"{row['old_p99_ms']:.2f} | {row['new_p99_ms']:.2f} | {row['p99_pct']:+.2f}% | "
            f"{row['old_errors']}/{row['new_errors']} |"
        )
    (output_dir / "summary.md").write_text("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description="Benchmark mutex vs lockfree map by commit")
    parser.add_argument("--repo", default=str(Path.home() / "metassr"), help="Path to metassr repo")
    parser.add_argument("--app", default=str(Path(__file__).parent / "apps" / "metassr-app"), help="Path to metassr benchmark app")
    parser.add_argument("--mutex-commit", default="fbc73bc411e55ac94743f5302c99c1da95febeab^")
    parser.add_argument("--lockfree-commit", default="8c36012b3fea78304e193898d4568608ecd0affa")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--path", default="/api/bench", help="HTTP path to benchmark")
    parser.add_argument("--output", default=str(Path(__file__).parent / "reports" / "mutex-vs-lockfree"))
    args = parser.parse_args()

    check_deps()
    repo = Path(args.repo).expanduser().resolve()
    app = Path(args.app).expanduser().resolve()
    output_root = Path(args.output).expanduser().resolve()
    temp_root = Path("/tmp/metassr-bench-worktrees")
    temp_root.mkdir(parents=True, exist_ok=True)

    if not app.exists():
        print(f"Benchmark app not found: {app}", file=sys.stderr)
        sys.exit(1)

    install_cmd = ["npm", "ci"] if (app / "package-lock.json").exists() else ["npm", "install"]
    print("Installing benchmark app dependencies...")
    run(install_cmd, cwd=app, capture_output=False)

    path = args.path if args.path.startswith("/") else f"/{args.path}"
    old_result = benchmark_commit(repo, app, args.mutex_commit, args.port, path, temp_root)
    new_result = benchmark_commit(repo, app, args.lockfree_commit, args.port, path, temp_root)
    summary = summarize(old_result, new_result)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_output = output_root / stamp
    write_report(run_output, old_result, new_result, summary)

    print(f"\nSaved results to {run_output}")
    for row in summary:
        print(
            f"{row['scenario']}: RPS {row['old_rps']:.0f} -> {row['new_rps']:.0f} ({row['rps_pct']:+.2f}%), "
            f"P99 {row['old_p99_ms']:.2f}ms -> {row['new_p99_ms']:.2f}ms ({row['p99_pct']:+.2f}%)"
        )


if __name__ == "__main__":
    main()

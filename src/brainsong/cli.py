import argparse
import os
import json
import signal
import sys
import warnings
from getpass import getpass, GetPassWarning
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .pipeline import load, run
from .provider import OfficialGLM
from .search_log import session, web_search
from .secrets import api_key, KeyConfigurationError, save_key
from .state import State


def prompt_key(*, persist=False):
    if not sys.stdin or not sys.stdin.isatty():
        return ""
    if sys.platform == "win32":
        # Windows NUL can pass isatty() but has no interactive console.
        import ctypes
        import msvcrt
        mode = ctypes.c_ulong()
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
        if not ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return ""
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            mode = "加密保存" if persist else "仅本次使用"
            return getpass(f"请输入智谱 API Key（隐藏输入，{mode}）: ").strip()
        except (EOFError, GetPassWarning):
            return ""


def main():
    parser = argparse.ArgumentParser(description="Brainsong Today 官方智谱每日简报")
    parser.add_argument("--root", default=".")
    parser.add_argument("--setup-key", action="store_true", help="为当前 Windows 用户加密保存智谱密钥，不联网")
    parser.add_argument("--check-api", action="store_true", help="各测试一次智谱搜索和模型接口，显示状态和业务码")
    parser.add_argument("--offline", action="store_true", help="只使用本地样例；不联网、不调用模型、不推送")
    parser.add_argument("--fixture", default="tests/fixtures/briefing.json")
    parser.add_argument("--no-ai", action="store_true", help="关闭模型筛选摘要；不关闭付费搜索")
    parser.add_argument("--send", action="store_true", help="明确启用飞书发送，默认仅生成本地报告")
    parser.add_argument("--state")
    parser.add_argument("--resume", action="store_true", help="复用候选缓存，执行配置中的定向补搜，不重抓信源列表")
    parser.add_argument("--cached-only", action="store_true", help="只补分析缓存候选，不执行信源列表采集或常规搜索")
    parser.add_argument("--prune-only", action="store_true", help="只清理过期候选（无日期按首次发现时间），不搜索、不推送")
    parser.add_argument("--clear-review-day", type=date.fromisoformat,
                        help="仅清除指定日期未发送的已检验结果；保留原始候选和发送历史")
    args = parser.parse_args()
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    # Actions cancellation sends SIGINT then SIGTERM. Unwind the pipeline's
    # finally block so completed diagnostics and candidates can be uploaded.
    def cancelled(signum, frame):
        raise SystemExit(130)
    previous = {sig: signal.signal(sig, cancelled) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        if args.setup_key:
            if len(sys.argv) != 2:
                parser.error("--setup-key 请单独使用")
            print("将加密保存或替换当前 Windows 用户的智谱密钥。环境变量优先。")
            save_key(prompt_key(persist=True))
            print("密钥已加密保存，未调用 API。")
            return
        if args.check_api:
            cfg, _, sources = load(args.root)
            key = api_key() or prompt_key()
            if not key:
                parser.error('需要智谱 API Key 才能测试')
            provider = OfficialGLM(key, cfg['ai']['model'])
            failed = False

            def check_search():
                with session(Path(args.root), today, key, check_api=True):
                    if cfg.get('routing'):
                        from .routing import Router
                        ledger = State(str(args.state or Path(args.root)/'state/brainsong.sqlite3')+'.preview.sqlite3')
                        try:
                            router = Router(provider,cfg,sources,today,ledger.db)
                            result = router.lookup('机动','国内','bciwiki','脑电耳机')
                            if not provider.calls['search'] or provider.diagnostics:
                                raise RuntimeError('无可用的搜索测试结果')
                            return result
                        finally:
                            ledger.close()
                    return web_search(provider, '脑电耳机', recency='oneDay', topic='接口测试')

            try:
                for name, probe in [
                    ('search', check_search),
                    ('chat', lambda: provider.chat('只返回 JSON 对象 {"ok":true}', {}, max_tokens=1024)),
                ]:
                    try:
                        probe()
                        print(name, '成功', flush=True)
                    except Exception as exc:
                        failed = True
                        detail = provider.diagnostics[-1] if provider.diagnostics else {}
                        if detail.get('endpoint') == name:
                            print(name, 'HTTP', detail['http'], '业务码', detail.get('code', '未提供'), flush=True)
                        else:
                            print(name, '失败', type(exc).__name__, flush=True)
            finally:
                provider.client.close()
            raise SystemExit(int(failed))
        if args.clear_review_day:
            if args.send or args.offline or args.resume or args.cached_only or args.prune_only:
                parser.error("--clear-review-day 不能与采集、发送或其他维护选项组合")
            if args.clear_review_day > today:
                parser.error("不能清理未来日期的核验结果")
            path = args.state or Path(args.root) / 'state/brainsong.sqlite3'
            state = State(path)
            try:
                result = state.clear_unsent_reviews(args.clear_review_day)
            finally:
                state.close()
            print(json.dumps({'clear_review_day': args.clear_review_day.isoformat(),
                              **result}, ensure_ascii=False))
            return
        if args.prune_only:
            if args.send or args.offline or args.resume or args.cached_only:
                parser.error("--prune-only 不能与采集、发送或离线选项组合")
            cfg, _, _ = load(args.root)
            path = args.state or Path(args.root) / 'state/brainsong.sqlite3'
            state = State(path)
            try:
                before = state.db.execute('SELECT count(*) FROM candidate_inputs').fetchone()[0]
                from .major import ReleaseWatch
                watch = ReleaseWatch(cfg,today) if cfg.get('major_releases',{}).get('enabled') else None
                state.prune(today, cfg['lookback_days'], release_watch=watch, drop_undated=True,
                            use_first_reported=cfg.get('strict_event_freshness', False))
                after = state.db.execute('SELECT count(*) FROM candidate_inputs').fetchone()[0]
            finally:
                state.close()
            print(json.dumps({'prune_only': True, 'removed': before - after,
                              'remaining': after}, ensure_ascii=False))
            return
        result = run(args.root, today, offline=args.offline, no_ai=args.no_ai, send=args.send,
                     fixture=Path(args.root) / args.fixture, state_path=args.state, resume=args.resume, cached_only=args.cached_only,
                     key_prompt=prompt_key)
        print(json.dumps(result, ensure_ascii=False))
        if args.send and result.get('sent') and os.getenv('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'],'a',encoding='utf8') as output:
                output.write('sent_day=' + today.isoformat() + '\n')
        if args.send and result.get('empty_ok') and not result['items']:
            print('本轮没有合格资讯，保留下一次检查。', flush=True)
            return
        if args.send and not result['sent']:
            print('未完成发送，请查看候选数量和发送记录；本次任务不标记成功。', flush=True)
            raise SystemExit(2)
    except KeyConfigurationError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as exc:
        logs = Path(args.root) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        with (logs / f"{today}.log").open("a", encoding="utf-8") as handle:
            handle.write(f"\n{today} | fatal | {type(exc).__name__}\n")
        print("运行未完成，错误类型：" + type(exc).__name__ + "。请查看logs和state，不输出密钥或服务器响应。")
        raise SystemExit(1) from None
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    main()



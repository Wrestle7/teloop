"""本机交互入口。"""
import asyncio
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from agent_harness.config import AgentConfig
from agent_harness.conversation import ChatError, Conversations, MAX_MESSAGE
from agent_harness.project_chat import decide, proposal

HELP = """/new  新对话    /sessions  浏览历史    /resume 编号或ID  继续
/history  查看消息    /file 路径  附加文本到下一条消息    /clear  移除附件
/multi  多行输入，以单独一行 . 结束    /exit  退出    Ctrl+C  停止回复
/auto  自动协作    /read  仅读取    /chat  仅聊天    /revoke  收回目录授权
/diff  预览草稿    /apply  确认写回    /discard  放弃草稿"""


def plain(text):
    return "".join(c for c in text if c in "\n\t" or c.isprintable())


def activity(event):
    print("\n  · " + plain(event["label"]), flush=True)
    if event.get("output"):
        print(plain(event["output"]))


async def confirm(kind, detail):
    print("\n" + plain(detail))
    return input("允许这次操作？[y/N] ").strip().lower() == "y"


def draft_menu(chat, cid, cmd=""):
    draft = proposal(chat, cid)
    if not draft:
        if cmd:
            print("没有待写回的草稿。")
        return
    print(f"草稿 · {plain('、'.join(draft['paths']))} · {plain(draft['test'] or '当前版本未测试')}")
    if not cmd:
        print("/diff 查看差异   /apply 写回   /discard 放弃")
        return
    print(plain(draft["diff"]))
    if cmd == "/diff":
        return
    prompt = f"确认写回 {chat.workspace} ？" if cmd == "/apply" else "确认放弃这份草稿？"
    if input(plain(prompt) + " [y/N] ").strip().lower() == "y":
        print(plain(decide(chat, cid, draft["version"], cmd == "/apply")))


def show(chat, cid):
    chat.recover(cid)
    for row in chat.history(cid):
        print("\n你 ›", plain(row["question"]))
        for event in row["events"]:
            activity(event)
        print("teloop ›", plain(row["answer"]))
        if row["reason"]:
            print(plain(row["reason"]))
    draft_menu(chat, cid)


def sessions(chat):
    rows = chat.recent()
    for i, row in enumerate(rows, 1):
        print(f'{i:>3}  {row["id"][:8]}  {plain(row["title"])}')
    if not rows:
        print("当前目录还没有对话。")
    return rows


def attach(chat, name):
    root = Path(chat.workspace)
    path = (root / name.strip('"')).resolve(strict=True)
    rel = path.relative_to(root)
    if not path.is_file() or any(p.startswith(".") for p in rel.parts):
        raise ChatError("只能附加工作目录内的普通非隐藏文本文件。")
    if path.suffix.lower() in {".pem", ".key", ".pfx"} or path.stat().st_size > MAX_MESSAGE:
        raise ChatError("附件过大或属于敏感文件类型。")
    return f"\n\n附件 {rel.as_posix()}\n{path.read_text(encoding='utf-8-sig')}"


def terminal(chat, args):
    once = args.once is not None
    mode = "chat" if once else "auto"
    text = args.once if once else getattr(args, "prompt", None)
    cid, file = uuid4().hex, ""
    if not once:
        print(f"teloop  ·  {chat.config.model}  ·  {chat.workspace}")
        print("直接聊，也可以让我看项目、改文件或跑测试。/sessions 历史  /help 帮助  /exit 退出")
        if not chat.config.has_api_key:
            print("请在 .env 中配置模型密钥后重启。")
    if args.latest or args.pick:
        rows = sessions(chat) if args.pick else chat.recent()
        if rows:
            choice = input("对话编号 › ") if args.pick else "1"
            if not choice.isdecimal() or not 1 <= int(choice) <= len(rows):
                raise ChatError("请选择列表内的编号。")
            cid = rows[int(choice) - 1]["id"]
            if not once:
                show(chat, cid)
    while True:
        try:
            line = (input("\n你 › ") if text is None else text).strip()
            text = None
            if not line:
                if once:
                    raise ChatError("消息不能为空。")
                continue
            if not once and line.startswith("/"):
                cmd, _, arg = line.partition(" ")
                if cmd in ("/exit", "/quit"):
                    return 0
                if cmd == "/new":
                    cid, file = uuid4().hex, ""
                    print("已开始新对话。")
                elif cmd == "/history":
                    show(chat, cid)
                elif cmd in ("/auto", "/read", "/chat"):
                    mode = cmd[1:]
                    print({"auto": "自动协作", "read": "只读，不能修改或执行测试", "chat": "仅聊天，不调用工具"}[mode])
                elif cmd == "/revoke":
                    chat.grants.discard(cid)
                    print("已收回当前对话的目录授权。")
                elif cmd in ("/diff", "/apply", "/discard"):
                    draft_menu(chat, cid, cmd)
                elif cmd == "/sessions":
                    sessions(chat)
                elif cmd == "/resume":
                    rows = chat.recent()
                    if arg.isdecimal() and 1 <= int(arg) <= len(rows):
                        cid = rows[int(arg)-1]["id"]
                    else:
                        cid = chat.resolve(arg.strip())
                    file = ""
                    show(chat, cid)
                elif cmd == "/file":
                    file = attach(chat, arg)
                    print("下一条消息将把此文件发给模型并存入对话。/clear 可取消。")
                elif cmd == "/clear":
                    file = ""
                elif cmd == "/multi":
                    line = "\n".join(iter(lambda: input("… "), "."))
                else:
                    print(HELP)
                if cmd != "/multi":
                    continue
            if not once:
                print("teloop › ", end="", flush=True)
            row = asyncio.run(chat.send(cid, line + file, uuid4().hex,
                                        lambda s: print(plain(s), end="", flush=True),
                                        mode=mode, confirm=confirm, action=activity))
            file = ""
            print()
            if row["reason"]:
                print(plain(row["reason"]), file=sys.stderr)
            if not once:
                draft_menu(chat, cid)
            if once:
                return int(row["status"] != "done")
        except EOFError:
            return 0
        except KeyboardInterrupt:
            print("\n已停止。")
            if once:
                return 130
        except (ChatError, ValueError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            if once:
                return 1


def start(args):
    try:
        root = getattr(args, "workspace", Path.cwd()).resolve(strict=True)
        if not root.is_dir():
            raise ChatError("工作空间必须是目录。")
        cfg = AgentConfig.from_env(args.env_file, provider=args.provider).with_model(args.model)
        chat = Conversations(cfg, root)
        return terminal(chat, args)
    except (ChatError, sqlite3.Error, OSError, ValueError) as exc:
        print(f"无法打开对话。{exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        return 0

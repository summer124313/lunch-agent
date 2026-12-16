"""单独测试两个 API，先确认 key 和网络没问题。"""

from agent import call_mimo
from tools import web_search


def main() -> None:
    print("=" * 50)
    print("1. 测试 MiMo")
    print("=" * 50)
    try:
        message, _meta = call_mimo(
            [{"role": "user", "content": "请只回复四个字：连接成功"}]
        )
        print(message.get("content") or "(没有返回文字)")
    except Exception as exc:
        print(f"失败：{exc}")

    print()
    print("=" * 50)
    print("2. 测试 DeepSeek 搜索")
    print("=" * 50)
    print(web_search("北京国贸 午饭", count=3))


if __name__ == "__main__":
    main()

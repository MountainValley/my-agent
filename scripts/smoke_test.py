from my_agent.agent import Agent


def main() -> None:
    # 跑一次对话
    agent = Agent()
    print(agent.chat("u1", "我出差喜欢什么座位？"))


if __name__ == "__main__":
    main()

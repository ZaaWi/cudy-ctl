from cudy_collector import Config
from cudy_collector.collector import run


def main() -> None:
    run(Config.from_env())


if __name__ == "__main__":
    main()
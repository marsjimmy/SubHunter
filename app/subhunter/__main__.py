"""允许 `python -m subhunter` 直接启动服务。"""
from .server import main

if __name__ == "__main__":
    raise SystemExit(main())
#!/usr/bin/env python3
"""服务启动入口。

用隔离模式运行：``python3 -I run_server.py --port 8080``。
``-I`` 下 sys.path 不含当前目录，这里显式加入项目根，避免被植入的
同名模块（如 json.py）劫持导入。
"""

import os
import sys

if __name__ == "__main__":
    project_root = os.path.dirname(os.path.abspath(__file__))
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

    from manual_service.server import main

    main()

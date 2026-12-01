#!/usr/bin/env python3
"""复跑测试入口。

用隔离模式运行：``python3 -I run_tests.py``。
``-I`` 下 sys.path 不含脚本目录/当前目录，因此这里显式把项目根加入路径，
避免工作目录中被植入的同名模块（如 json.py）被导入。
"""

import os
import sys
import unittest

if __name__ == "__main__":
    project_root = os.path.dirname(os.path.abspath(__file__))
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

    loader = unittest.TestLoader()
    suite = loader.discover(
        start_dir=os.path.join(project_root, "tests"),
        pattern="test_*.py",
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)

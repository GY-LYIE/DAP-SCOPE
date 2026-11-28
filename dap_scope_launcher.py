"""PyInstaller 入口。

打包后 __name__ 为 "__main__"，采样子进程由 multiprocessing 的 spawn 方式重新启动本 exe，
因此必须在任何界面代码之前调用 freeze_support()。
"""

from multiprocessing import freeze_support


if __name__ == "__main__":
    freeze_support()
    from dap_scope.app import main

    main()

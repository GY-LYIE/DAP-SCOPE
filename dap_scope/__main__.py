from multiprocessing import freeze_support


if __name__ == "__main__":
    # Windows 派生采样进程时，界面只从主进程入口加载。
    freeze_support()
    from .app import main

    main()

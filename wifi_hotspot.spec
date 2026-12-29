# -*- mode: python ; coding: utf-8 -*-

block_cipher = None

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('assets/icon.ico', 'assets'),
        ('assets/chevron_down.png', 'assets'),
        ('assets/check.png', 'assets'),
        # 只读原生网卡快照助手；Python 负责校验与回退，见 core/netprobe.py。
        ('native/bin/canwifi-netprobe.exe', 'native'),
    ],
    hiddenimports=['PyQt6.QtCore', 'PyQt6.QtGui', 'PyQt6.QtWidgets'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # http.client 与 email.parser 是测速请求和 HTTP 响应解析的运行时依赖。
        'tkinter', 'unittest', 'html',
        'pydoc', 'doctest', 'pip', 'setuptools', 'PIL', 
        'numpy', 'pandas', 'scipy', 'matplotlib', 'PyQt6.QtNetwork',
        'PyQt6.QtMultimedia', 'PyQt6.QtDBus', 'PyQt6.QtWebEngine',
        'PyQt6.QtWebEngineCore', 'PyQt6.QtWebEngineWidgets',
        'PyQt6.QtPositioning', 'cryptography', 'lib2to3',
        # win32security（受保护安装目录/状态目录 ACL 校验）依赖 pywintypes，不能排除。
        '_decimal', 'win32com', 'pythoncom',
        'pkg_resources', 'IPython', 'jedi', 'colorama',
        # WinRT 的异步投影依赖 asyncio，而 asyncio 又依赖 concurrent 和 logging。
        'distutils', 'multiprocessing',
        'pdb', 'pickle', 'tty', 'webbrowser', 'xmlrpc',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# 删除不需要的二进制文件
a.binaries = [x for x in a.binaries if not x[0].startswith('opengl32')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6OpenGL')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Pdf')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Quick')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Qml')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Network')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Svg')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Test')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Designer')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Help')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Location')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Multimedia')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6WebEngine')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6Positioning')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6DBus')]
a.binaries = [x for x in a.binaries if not x[0].startswith('Qt6PrintSupport')]
a.binaries = [x for x in a.binaries if not x[0].startswith('imageformats/qtga')]
a.binaries = [x for x in a.binaries if not x[0].startswith('imageformats/qtiff')]
a.binaries = [x for x in a.binaries if not x[0].startswith('imageformats/qwebp')]
a.binaries = [x for x in a.binaries if not x[0].startswith('imageformats/qpdf')]
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='canwifi',
    debug=False,
    bootloader_ignore_signals=False,
    # strip=True 会把 python312.dll 裁掉约 10 KB，导致打包后的 EXE 启动时
    # 加载 Python DLL 失败（Windows 弹窗/直接退出）。保留未裁剪的运行时。
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/icon.ico',
    version='file_version_info.txt',
    uac_admin=True,
)

# onedir：安装目录包含 canwifi.exe 与 _internal\\ 资源，程序与只读原生助手
# 始终从同一受保护安装树运行，不再每次启动解包到用户可写临时目录。
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='canwifi',
)

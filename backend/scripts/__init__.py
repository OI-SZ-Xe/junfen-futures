# 文件路径: backend/scripts/__init__.py
# 用途: 把 scripts 变成一个包，使其既能 `python scripts/xx.py` 运行，
#       也能 `python -m scripts.xx` 运行（后者对相对导入与 sys.path 更友好）。

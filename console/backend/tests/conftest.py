"""console 测试公共环境：显式声明使用内置 dev 凭证密钥（T5：不配置即报错，测试显式声明豁免）。"""
import os

os.environ.setdefault("HENGSHU_CRED_INSECURE_DEV", "1")

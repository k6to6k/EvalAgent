"""Adapter 抽象基类:四探针方法(query/retrieve/inject/audit) + capability() 能力声明。

依赖铁律:adapters/ 只能 import 本包,不得反向依赖上层。
TODO(M2): 按《适配器协议规范 v1.1》冻结签名实现
"""

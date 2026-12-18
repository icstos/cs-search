"""内容索引（文本文档内容倒排）：与 FRN 文件名索引深度整合。

模块分工（依赖方向单向，无环）：

``textio``     文本读取：编码识别（UTF-8 / GBK / UTF-16）、二进制防护、大文件按行截断
``tokenizer``  文本处理：分词归一化、停用词过滤、查询解析（AND / OR）
``index``      单卷内存倒排：文档 ID = FRN，词条 → 倒排表（定宽数组 + 二分）
``store``      持久化：``.csctx`` 纯二进制（前置编码词表 + varint 倒排 + 文档基线）
``selector``   文档筛选层：从 FRN 索引筛「内容文件夹子树 + 文本扩展名」的候选文件
``watcher``    变更汇流 + 防抖（USN 增量线程 → 内容工作线程）
``snippets``   命中片段：把正文里每一次命中切成一张卡片（行号 + 上下文 + 命中词）
``engine``     门面：``ContentEngine`` 端口实现（启动对齐 / 增量 / 落盘 / 搜索）

ID 复用铁律：**文档唯一 ID 就是 NTFS FRN**；内容索引不存路径 / 名称 / 展示用时间，
命中后拿 FRN 回文件名索引取（``VolumeIndex.lookup_slot`` → ``entry`` / ``rows``）。
"""

from csearch.infra.content.engine import ContentIndexEngine

__all__ = ["ContentIndexEngine"]
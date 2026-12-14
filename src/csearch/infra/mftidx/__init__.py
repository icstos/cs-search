"""自研 NTFS 索引内核（不依赖 Everything / pnqi / 任何第三方搜索 SDK）。

模块分工（依赖方向单向，无环）：

``codec``      纯编解码：LEB128 变长整数、FILETIME → 27 位日期码
``winvol``     卷层：管理员校验、固定 NTFS 卷枚举、原始卷扇区对齐读取
``mft``        ``$MFT`` 全量扫描：dissect.ntfs 拿物理分布，struct 直读字段
``usn``        USN 变更日志：DeviceIoControl 查询/读取 + 记录解析
``binfmt``     纯二进制索引文件：128B 头 + 定宽数组 + 前置编码名字块
``volume``     单卷内存索引：名称序数组 + 二分 + 子串扫描 + FRN 路径拼接
``engine``     ``SearchEngine`` 端口实现：多卷合并、排序分页、增量节拍

分工铁律：**索引里没有任何完整路径**。落盘只有「FRN + 父 FRN + 名字 + 属性」，
显示时才由 FRN 父子链实时拼出。
"""
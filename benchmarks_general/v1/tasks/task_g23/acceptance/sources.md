# 目录范围

原始数据来自美国内政部美国地质调查局（Department of the Interior / USGS）[ComCat 查询服务](https://earthquake.usgs.gov/fdsnws/event/1/)及贡献网络 CI 等，快照为 2026-12-27 UTC。[USGS 署名及版权说明](https://www.usgs.gov/information-policies-and-instructions/copyrights-and-credits)说明 USGS 自制资料在美国属公有领域。这里仅抽取目录标识、时刻、位置和震级等观测事实，保留事件 ID 与类型，不包含图像或第三方说明文字。

两次查询均按事件发生时刻筛选。经纬度单位为度，西经为负数。本题矩形为纬度 35 至 36、经度 −118 至 −117，边界全含。所有截取时段均左闭右开。下列覆盖说明只针对原始目录快照中满足条件的记录。

- G 为 event-global.csv。[全球查询](https://earthquake.usgs.gov/fdsnws/event/1/query?format=csv&starttime=2019-07-04&endtime=2019-07-08&minmagnitude=4.5&orderby=time-asc)原始下限 4.50。本包取 UTC 2019-07-05 12:00 至 2019-07-06 03:28，并且只保留震级至少 5.50 或在原始区域查询中达到 4.30 的事件。故在本题矩形内保留此时段所有达到 4.50 的记录，在矩形外仅保留达到 5.50 的记录。
- R 为 event-region.csv。[区域查询](https://earthquake.usgs.gov/fdsnws/event/1/query?format=csv&starttime=2019-07-04&endtime=2019-07-09&minmagnitude=4&minlatitude=35&maxlatitude=36&minlongitude=-118&maxlongitude=-117&orderby=time-asc)覆盖本题矩形，原始下限 4.00。本包再取 UTC 2019-07-06 03:19 至 03:37，保留达到 4.30 的全部记录。

id 是事件标识，time 是发生时刻，updated 是资料后续更新时刻，两者均为 UTC。mag 是未做本题显示舍入的震级，magType 是原记录类型。本题只做目录数值筛选，不把不同类型视为严格等价的物理测量。

# 三平台 ID 获取指引

本文说明如何获取各平台的**车系 ID** 和**城市 ID**，这些均为可从平台 URL 直接提取的公开信息。

> ⚠️ 平台认证凭证（AUTOHOME_AUTH、YICHE_SIGN_KEY 等）不在本文档范围内，需自行获取。

---

## 汽车之家

### 车系 ID（autohome_id）

打开汽车之家任意车系页面，URL 中的数字即为车系 ID：

```
https://www.autohome.com.cn/425/        →  autohome_id = 425
https://www.autohome.com.cn/3813/       →  autohome_id = 3813
```

### 省份 ID

汽车之家按省份查询经销商，常用省份 ID：

| 省份 | ID | 省份 | ID |
|------|-----|------|-----|
| 北京 | 2 | 广东 | 19 |
| 上海 | 9 | 浙江 | 10 |
| 江苏 | 11 | 四川 | 28 |
| 山东 | 15 | 湖北 | 17 |
| 河南 | 16 | 福建 | 13 |

完整省份 ID 列表可在汽车之家经销商搜索页的 Network 请求中找到。

---

## 懂车帝

### 车系 ID（dcd_series_id）

可以**不填**，系统在首次执行 `run_specs` 时会通过搜索接口自动补全。

如需手动填写，打开懂车帝车系页面：

```
https://www.dongchedi.com/auto/series/2024/     →  dcd_series_id = 2024
```

### 城市名称（dcd_city_name）

懂车帝使用城市中文名查询，如"北京"、"上海"、"广州"。

系统内置 80 个活跃城市，存储在 `city` 表的 `dcd_city_name` 字段，通过 `docs/init_data.sql` 初始化。

---

## 易车

### 车系 Slug（yiche_slug）

打开易车任意车系页面，URL 中的拼音部分即为 slug：

```
https://car.yiche.com/xuanyi/           →  yiche_slug = xuanyi
https://car.yiche.com/tiida/            →  yiche_slug = tiida
```

### 城市 ID（yiche_city_id）

易车城市 ID 为数字，存储在 `city` 表的 `yiche_city_id` 字段，通过 `docs/init_data.sql` 初始化。

常用城市 ID：北京=1, 上海=2, 广州=167, 深圳=168, 杭州=52。

---

## 在系统中配置车系

通过前端「经销商/车型」Tab 的车系管理，或直接调用 API：

```bash
curl -X POST http://localhost:8088/api/series \
  -H "Content-Type: application/json" \
  -d '{"name":"轩逸","brand_type":"own","autohome_id":"3813","yiche_slug":"xuanyi"}'
```

> `dcd_series_id` 可不填，系统首次采集时会自动补全。

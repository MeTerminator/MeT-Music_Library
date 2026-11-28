# MeT-Music Library

MeT-Music 的外置曲库。服务按平台和歌曲 ID 查询本地缓存，缺少可用文件时从固定的 v1 地址 `https://music.met6.top:444/api/web/song/url/v1` 重新取链并下载。

## 配置和启动

需要 Python 3.12 或以上版本。修改项目根目录的 `config.json`，再运行以下命令。

```sh
uv sync --locked
uv run --locked python main.py
```

| 配置                | 默认值  | 含义                                                                              |
| ------------------- | ------- | --------------------------------------------------------------------------------- |
| `port`              | `8765`  | 本机 HTTP 监听端口                                                                |
| `prefix`            | `""`    | 同时加在播放查询和音频地址前的路径前缀                                            |
| `quality`           | `hires` | Library 请求的音质。QQ 的 `hires` 转为 `rs`，网易云使用 `hires`                   |
| `realtime_playback` | `true`  | 是否允许从正在下载的文件播放                                                      |
| `data_dir`          | `data`  | SQLite 和音频所在目录。相对路径以配置文件所在目录为基准，也可设为绝对路径 `/data` |

在「全局设置 → 本地曲库」启用功能，填写默认地址 `http://127.0.0.1:8765/playback`。如果配置 `"prefix": "/library"`，则查询路径为 `/library/playback`，返回的音频链接以 `/library/audio/` 开头。

服务监听 `127.0.0.1`，同一数据目录应由一个服务进程管理。交互文档位于 `/docs`，机器可读契约位于 `/openapi.json`。

默认允许任意来源、HTTP 方法和请求头通过 CORS 检查。需要限制来源时，可将环境变量 `MET_MUSIC_LIBRARY_CORS_ORIGINS` 设为逗号分隔的来源列表。

## 查询契约

向 `/playback` POST JSON。配置了前缀时，使用带前缀的路径。

```json
{ "id": "0005dirY2kDGd8", "platform": "qq" }
```

网易云音乐示例：

```json
{ "id": 347230, "platform": "netease" }
```

`id` 和 `platform` 均为必填字段。`platform` 使用 `qq` 或 `netease`，`id` 接受字符串或整数，网易云歌曲 ID 为数字。Library 根据明确指定的平台查询缓存和请求 v1。现有 UI 传入的其他字段会被忽略，音质仍以 Library 配置为准。缺少字段或值无效时返回 HTTP 422。

可播放时返回 HTTP 200 和本地音频地址，音质字段反映 v1 实际返回的文件。

```json
{
  "use_local": true,
  "url": "http://127.0.0.1:8765/audio/11111111111111111111111111111111.flac",
  "quality": { "level": "SQ", "label": "无损 FLAC", "format": "flac" }
}
```

本地暂无可用音频时返回 HTTP 200 和 `{"use_local": false}`，UI 继续使用云端音源。

## 下载、播放和索引

- 开启实时播放时，Library 取链并确定文件大小后返回本地地址，同时开始按连续区间下载。音频地址支持 GET、HEAD，以及有界、开放结尾和后缀形式的单个字节 Range。有效 Range 返回 206，越界返回 416。
- 播放请求优先读取已写入的字节。缺少的区间从云端流式拉取，边接收边写入，播放请求和后台任务共用在途区间。浏览器提前拖动产生的下载也会被后台复用。源站返回完整文件时，Library 用同一个连续下载供播放读取。
- 关闭实时播放时，首次查询立即返回未命中并启动后台下载。完整文件落盘后，下次查询返回本地音频地址。下载完成的歌曲可直接从本地播放。未完成的文件重启后只有在重新取链确认强 ETag、大小和音质等条件匹配时才复用已验证区间。
- 音频保存为 `data/YYYY-MM-DD/歌曲名 - 歌手1_歌手2 [音质].后缀`，日期为服务所在机器的本地日期。命名沿用 UI 下载页的字段顺序和音质标签。服务会替换非法路径字符、限制文件名长度，并给重名文件加编号。
- 下载时使用同目录的 `.part` 文件，完整后改为正式文件名。曲目元数据、音频路径、已存区间及完成状态由 SQLAlchemy ORM 管理，保存在现有的 `data/library.sqlite3` 中。

## 专辑封面

音频下载完成后，Library 在后台下载专辑封面。QQ 音乐优先使用专辑 `pmid`，网易云音乐使用 v1 返回的专辑图片地址。曲库只缓存可嵌入封面的格式，包括 FLAC、MP3、M4A/MP4、常见 Ogg 音频和 WAV。NAC 等不支持的格式返回未命中，由 UI 继续使用云端音源。旧版留下的此类文件保留在磁盘上。封面来源不可用或嵌入失败时，已下载的受支持音频仍可播放。

Library 启动时会处理 SQLite 中已下载完成的歌曲。已有内嵌封面时直接使用。找不到可用封面时，原文件直接归档，并记录已检查的状态，重启后也不会重复请求。

每个音质只长期保留一个归档音频。下载或处理封面期间返回带 `?v=downloading` 的音频地址。这个地址始终按收到的原始音频字节和长度响应 Range，封面写入后也能继续读取同样的区间。处理完成后，新的播放查询返回无查询参数的归档地址，按归档文件的长度和 ETag 响应 Range。

已发出的下载链接通过 `data/.downloading/` 下的临时硬链接保留原始字节。硬链接在封面置换前与下载文件共用磁盘块，置换后只为仍在使用的下载链接保留旧字节。链接闲置一小时后会回收，已失效的下载链接可重新查询播放地址。

### 清理旧版播放副本

旧版留下的 `.streams` 可以通过迁移命令清理。需要安装 FFmpeg。验证可以在服务运行时执行，应用迁移前先停止 Library。

```sh
uv run --locked python migrate_streams.py verify data/streams-migration.json
uv run --locked python migrate_streams.py apply data/streams-migration.json
```

迁移会比较每对文件的音频数据，先更新 SQLite 中的归档长度，再移除通过校验的原始副本。校验失败的文件会保留。

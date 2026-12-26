# LiveSync 操作手册 · 在 Mac 上用两个测试库完成首次同步

适用版本为 Obsidian 桌面端 1.15.1、官方 Self-hosted LiveSync 1.0.53、CouchDB 3.5.1 和 Caddy 2.10.2。手动同步实测于 2026-12-16。

**已有环境只想继续同步？直接看第 1 节。** 已经完成接入的库不需要再次初始化、导入设置或拉取重建。要复现实验，请在另一套全新获准的隔离环境按第 2～8 节执行。缺少本机专用启动器时可用附录。遇到问题查第 9 节。

| 你要做什么 | 从哪里开始 | 到哪一步结束 |
| --- | --- | --- |
| 重新连接已有测试库，传一条修改 | [1. 日常重连](#reconnect) | [7. 双向修改](#roundtrip) |
| 只想查日志、看笔记历史或检查本地数据 | [日常按钮与置顶命令](obsidian-livesync-guide.md#desktop-controls) | 查看即可，不用手动同步 |
| 从空库复现实验 | [2. 准备](#prepare) | [8. 完成核验](#finish) |
| A 已连接但 B 还没加入 | [4. A 的启用与首传](#first) | 先通过 [5. 首传核验](#verify)，再到 [6. B 加入](#join) |
| 排查提示、复核版本或更换测试主机 | [9. 排障](#help) | [附录 · 无专用启动器](#manual) |

> **只操作测试目录。** A 和 B 是同一份虚构资料的两个副本，指向同一个测试数据库。打开设置、同步或拉取前，先看 Obsidian 窗口标题。若为真实知识库、无法确认库名或目标已含重要资料，立即停下。不要在真实库里试填配置。生产试点另见[部署与运维手册 §4～5](obsidian-livesync-guide.md)。

<a id="reconnect"></a>

## 1. 下次继续使用这套测试环境

1. **检查隧道。** 在 Mac 新终端运行下面这条命令。这里不需要输入密码。

   ```bash
   curl -q --noproxy '*' -sS -o /dev/null -w '%{http_code}\n' --max-time 5 http://127.0.0.1:15984/
   ```

2. 如果原来的隧道窗口还在且返回 `401`，保持原窗口开启，跳到第 4 步。匿名请求被拒绝是预期结果。若显示 `000`，在 Mac 终端执行以下命令，也可以在 Finder 里双击同名文件。

   ```bash
   ~/test/LiveSync-Gate0.command
   ```

3. 选 **`2` 只重连隧道**，等到「隧道已验证（HTTP 401）」。保留此窗口。若提示端口被占用但没有已知隧道，先核对监听进程，不能仅凭 401 信任未知服务。若服务器重启后容器未运行，选项 2 不会启动容器，也不要改选 1，见第 9 节。
4. 只打开 `~/test/LiveSync-Test-A` 和 `~/test/LiveSync-Test-B`。在已打开的 Obsidian 里选「管理仓库 → 打开本地仓库」，用 `⌘⇧G` 输入目录路径。每次选中单个目录，不要选它们的父目录 `~/test`。若启动 Obsidian 可能自动打开真实库，先停下并确认有隔离的打开方式。
5. 手动模式下，在修改端保存笔记，等几秒。点左侧「打开命令面板」里的 `Self-hosted LiveSync: Sync now`，也可直接点左侧电脑和云图标 `Replicate / 复制`。两者只选一个。等完成，再在接收端同步一次，核对同一篇笔记。详细顺序见[第 7 节](#roundtrip)。
6. 收工前确认对端收到了修改。隧道窗口按 `Ctrl+C` 只会断开 Mac 转发，服务器测试容器继续运行。断开期间手动同步不可用。不要据此删除本地文件或重建数据库。

**菜单速查**　启动器是这台 Mac 单独准备的工具，内含已核对的 SSH 目标和主机指纹，不随仓库分发。换机器不要直接照搬。

| 菜单 | 何时用 | 会发生什么 |
| --- | --- | --- |
| `1` 首次初始化 | 仅全新的隔离试验 | 建测试容器、空库、账号和基线，成功后保持隧道 |
| `2` 重连 | 服务器测试环境仍在，Mac 隧道已断 | 复用现有数据，不建库、不重置口令 |
| `3` 首传核验 | A 首传完成、B **尚未接入**，另开一个终端 | 先记录首传，再等待双向测试，最后生成一次性回执 |

**只想排查时**，在 A 或 B 点左侧 `Show Log / 显示日志`，或点「打开命令面板」查看置顶项。看单篇历史前先打开笔记。若没有置顶项，按[手册 §4.4](obsidian-livesync-guide.md#desktop-controls)添加。置顶配置只改变菜单，不会自动发起同步或开启实时模式。

<a id="prepare"></a>

## 2. 准备全新试验

### 2.1 确认测试范围

- 服务器只运行本次获准的隔离项目。测试用 Caddy 在服务器 `127.0.0.1:15984` 接收转发，CouchDB 在容器网络内部提供服务。不要给 `15984` 或 `5984` 添加公网入站规则。
- 已有环境中保留了两库、容器、数据卷和回执。**不要为了重跑本手册清空它们。** 重做全流程时使用独立空环境和新的测试目录，确认端口可用。
- 不需要配置 COS、飞书或生产域名。此手册不覆盖手机、自动同步、大附件、离线冲突和备份恢复。同步不能替代备份。

### 2.2 准备两个目录和插件

| Mac 目录 | 开始时的内容 | 用途 |
| --- | --- | --- |
| `~/test/LiveSync-Test-A` | 一篇虚构笔记和一份能打开的 PDF | 唯一首传端 |
| `~/test/LiveSync-Test-B` | 除插件和本地设置目录 `.obsidian` 外为空 | 接收端，先不打开 |

1. 在 Finder 中确认两个目录相互独立，不位于真实库或其他同步目录内。不要从真实库复制 `.obsidian`。若目录不存在，可在 Finder 中新建。
2. 给 A 准备有明显辨识标记的测试材料。例如笔记 `雾灯岛观测日志.md` 和附件 `附件/雾灯岛观测卡.pdf`，编号 `WL-073`，图中有灯塔和三只海鸥。其他虚构样本也可以，记下对应的文件名和辨认点。
3. 从[官方插件 1.0.53 发布页](https://github.com/vrtmrz/obsidian-livesync/releases/tag/1.0.53)下载 `main.js`、`manifest.json`、`styles.css`。先核对发布来源。下步校验通过后，将三份文件分别放入两个空白安装目录 `<测试库>/.obsidian/plugins/obsidian-livesync/`。Finder 按 `⌘⇧.` 可切换隐藏文件显示。不要复制含连接配置的 `data.json`。
4. 在三个下载文件所在目录打开终端，运行 `shasum -a 256 main.js manifest.json styles.css`。有任意一项不匹配时不要启用。已经装好的测试库无需重新下载。试验期间不要更新插件。

| 1.0.53 发布文件 | SHA-256 |
| --- | --- |
| `main.js` | `57f51eb2c197fbef6b5dced3572e8da523c66b8623e61427b069bc69a6e75cdb` |
| `manifest.json` | `bd2a4c79b2e8d793186c1804bfe6f807ece20429315033194c377d4fb877ffb5` |
| `styles.css` | `e8f9b5881c4f0048a73245ba8679d5c4fd97ebb182cabe345d75b06e33f68ed4` |

### 2.3 在密码管理器分开保存四组口令

每组独立生成，建议各用 24 位以上的随机字母和数字。前两组须不同，且每组至少 12 个字符。SSH 登录身份与这四组口令无关。

| 顺序 | 用途 | 在哪里输入 |
| --- | --- | --- |
| ① 测试管理员 `gate0-admin` | 初始化、读回权限和核验 | 仅测试终端的菜单 1 和 3，永不填入 Obsidian |
| ② 测试成员 `sync-gate0` | 读写本测试库 | 菜单 1 连续输入两遍，A 的 CouchDB Password 填同一组，B 经设置导入 |
| ③ E2EE 口令 | 加密和解密内容 | A 的 E2EE 配置，B 沿用同一配置，不发给服务器 |
| ④ Setup URI 口令 | 加密这次传递的连接设置 | A 导出时设置，B 导入时解锁 |

若插件保存了独立 ID 密钥，另存其恢复码，见 §4.2。任何口令、Setup URI、恢复码和密钥都不要写进测试笔记、聊天、截图、命令行或仓库。

<a id="init"></a>

## 3. 初始化空库并建立隧道

**仅第一次，且启动器已指向确认过的全新隔离环境。** 本轮已跑完且仍在运行的环境用第 1 节。没有启动器请按[附录](#manual)创建服务和隧道。

1. 在 Mac 终端执行 `~/test/LiveSync-Gate0.command`。选 `1` 并按回车。后面每填一项都按一次回车。输入密码时终端不会显示星号，粘贴一次即可。
2. 按下表填写。口令的顺序是 **① → ② → ②**。

   | 终端提示 | 操作 |
   | --- | --- |
   | 管理员用户名 | 直接回车，用默认 `gate0-admin`，不要填 SSH 用户名 |
   | 管理员口令 | 粘贴 ① |
   | 成员账号 sync-gate0 的测试口令 | 从密码管理器重新复制 ② 并粘贴 |
   | 再次输入成员口令 | 再粘贴一次 ② |

3. 确认出现 `init 完成`，空库 `obsidian-gate0` 的 `doc_count=0`，成员角色为空，三个 CORS 来源均通过，匿名访问返回 401。随后还应看到 **隧道已验证（HTTP 401）**。
4. 这个窗口称为**隧道窗口**，保持开启。浏览器打开地址要求账号不代表需要在浏览器登录。用第 1 节的命令检查即可，不能把管理员凭据交给客户端。

<a id="first"></a>

## 4. A 库加密、连接和首次上传

### 4.1 只打开 A

1. 按第 1 节的目录选择方法打开 `~/test/LiveSync-Test-A`。先看窗口标题，再确认测试笔记和 PDF 都能打开。暂时不要接入 B。
2. 只有在已核对目录和插件来源后，才选「信任作者并启用插件」。按 `⌘,` 打开设置，进入「第三方插件」，确认 Self-hosted LiveSync 版本为 1.0.53 且开关已打开。
3. 若首次向导弹出，按 `Esc` 或取消。不要选择 `Restart and Initialise Server`、`Initialise or overwrite the remote` 或 `Overwrite Server`。这些操作可能删库重建。服务器已建好空库，只需配置普通成员连接。
4. 在设置左侧点 `Self-hosted LiveSync`，也可点第三方插件列表中该插件的选项按钮。进入「同步 → 远程配置」。找不到时清空左上角的搜索框或直接搜索「远程配置」。

### 4.2 先开启 E2EE

在「E2EE 配置」一栏点 **配置 / Configure**，不要点「配置并切换远端」。确认以下值。

| 字段 | 新测试库怎么填 |
| --- | --- |
| End-to-End Encryption / 端到端加密 | 开启 |
| Passphrase / 密码 | ③，不能填成员登录密码 |
| Obfuscate Properties / 属性加密 | 开启 |
| ID generation | 仅首次且尚无 ID 密钥时选 `Generate a random ID key`。已有密钥则保留当前设置 |
| Encrypt internal file Properties | 在支持此选项时开启 |
| Advanced → Encryption Algorithm | 保留本版本默认 v2 |
| Accept unencrypted content | 关闭 |

1. 点 `Proceed`。如果出现选择应用方式的页面，确认尚未连接其他远端，只在全新 A 选 `Apply settings only (advanced)` 并应用。不要选加入已有设备、重建、拉取或覆盖服务器。
2. 重新打开「远程配置」。检查「端到端加密」「属性加密」「加密内部文件属性」均显示 `true`。不要通过截图传递配置。
3. 再进「配置 → ID generation」。若显示已保存 ID 密钥，点 `Show current recovery code → Copy recovery code`，将它单独保存到密码管理器，然后取消退出，不改设置。
4. ID 恢复码用于还原生成数据块和混淆文档标识的密钥，不能代替 ③。若显示 `no ID key is saved`，则没有独立恢复码。已开始同步的库不要为了找回按钮重新生成密钥。

### 4.3 添加并激活 CouchDB 连接

1. 在「远程配置 → Connection settings → Saved connections」点 **+**，显示名填 `Gate0-Test`，远端类型选 `CouchDB`。
2. 逐项填写。以下地址只用于运行 SSH 隧道的这台 Mac。

   | 字段 | 测试值 |
   | --- | --- |
   | URL | `http://127.0.0.1:15984`，不拼接库名或查询串 |
   | Username | `sync-gate0` |
   | Password | ② |
   | Database Name | `obsidian-gate0` |
   | Use Internal API | 关闭 |
   | Custom Headers | 留空 |
   | Use JWT Authentication | 关闭 |

3. 点 **Test connection and save**。失败时不要选 `Save without connecting`，也不要开自动修复或改用管理员。先查第 9 节。
4. 返回后看见 `Gate0-Test (Active)` 才说明连接已选中。若有多个连接，先核对地址和库名再选 `Activate`。若显示生产连接，停止操作。

> **移动端 HTTPS 警告**　在本机桌面端，回环 HTTP 通过已核对主机身份的 SSH 隧道传输。手机上的 `127.0.0.1` 指手机自身，不要将本试验的 URI 或地址用于手机。正式跨设备接入必须使用证书有效的 HTTPS 域名。

### 4.4 启用同步，普通重启，再手动上传

这里有三个独立状态。第三方插件的开关负责加载插件，`Active` 表示选中连接，「启用 LiveSync」才让插件按已保存的配置启动同步功能。

1. 在 Obsidian 设置左上角搜索 **启用 LiveSync**，中间有一个空格。也可返回插件主页的「快速设置」。若找到「启用 LiveSync」那一行，点右侧「启用」。
2. 保存编辑，接受普通应用重启。没有提示时，在 A 按 `⌘P` 搜索「重新加载应用 / Reload app」。不要误选带 `Fetch`、`Rebuild` 或 `Initialise Server` 的操作。
3. 若找不到启用按钮，按 `⌘P` 搜索 `Copy settings`。能看到普通版导出命令说明已标记为配置完成，此时按 `Esc` 退出，先不导出。若也看不到，回到设置核对插件及第 1 步。
4. 等待插件扫描。按 `⌘P` 打开 `Self-hosted LiveSync: Show log`，检查是否已处理笔记和 PDF，且出现 `Initialized, NOW TRACKING!`。`Database is now ready` 仅说明本地数据库已打开。
5. 关闭日志，按 `⌘P` 执行一次 **`Self-hosted LiveSync: Sync now`**。该命令可能没有弹窗。日志出现 `Replication completed` 后进入第 5 节。首次空库可能先提示缺少同步参数，插件会尝试自动创建并回读。若后续没有完成提示，保留现场排查。

<a id="verify"></a>

## 5. A 首传完成后，先启动核验再接入 B

1. **保持隧道窗口不动。** 未使用专用启动器时按附录 D 操作。有启动器时，在 Mac 另开一个终端，执行 `~/test/LiveSync-Gate0.command`，选 **`3`**。这个窗口称为**核验窗口**。
2. 管理员用户名直接回车，口令填 ①。程序读取文档数和 A 阶段的成功写入记录。
3. 正常时会显示首传后文档数大于初始值，日志完整且有成功写入，随后显示 **首传核对通过**。CouchDB 还保存同步所需的文档，数量不必等于笔记和附件数量。
4. **停在等待提示，不要再按回车。** 此时才可以开始 B。若未通过，保持 B 空白，回到 §4.4。程序明确提示未生成回执时，修复问题后可以在 B 接入前重试核验。

<a id="join"></a>

## 6. B 库通过 Setup URI 加入

### 6.1 先打开空 B，再从 A 复制设置

1. 保留 A，另开 `~/test/LiveSync-Test-B`。确认标题是 `LiveSync-Test-B`，除配置外没有任何文件。若出现欢迎笔记或其他资料，暂停并确认空目录，不能擅自删除文件。
2. 信任已核对的插件并开启第三方插件开关。若首次向导弹出，按 `Esc` 退出。B 不需要手填连接或自行生成密钥。
3. 在密码管理器准备 ④。切回 **A**，按 `⌘P` 搜索 `Copy settings`，选择 **Copy settings as a new setup URI** 普通版，不选 `Full` 或包含自定义同步的版本。
4. 填入 ④。出现有效期选项时选 `Time-bound`，注意界面显示的截止时间。按提示复制 URI。它含有连接配置，只能在受控设备间传递，与口令走不同渠道。不要粘到浏览器、笔记或聊天窗口。
5. 切到 **B**，按 `⌘P` 搜索 `Use the copied setup URI (Formerly Open setup URI)`。先粘贴 URI，再从密码管理器取 ④ 填入 `Passphrase`，点 `Test Settings and Continue`。导入成功后清除剪贴板中的敏感内容。

### 6.2 核对拉取方向

> **必须先确认目标。** 只有确定当前是获准拉取的空测试库 B、A 的源文件仍完整且首传核对通过，才继续。拉取会重建 B 的本地同步数据库，可能覆盖 B 的同名文件。每次重新执行 Reset/Fetch 都须事先说明目标和影响并获得明确确认。不要在 A 或真实库执行。

| B 窗口中的问题 | 选择 | 作用 |
| --- | --- | --- |
| 如何加入 | `Join this device`，继续 | 让 B 加入 A 所用的远端 |
| 如何重启 | `Restart and Fetch Data` | 只重建 B 的本地同步状态，从服务器拉取 |
| 重启后如何处理版本 | **全部用远程文件覆盖**（`Overwrite all with remote files`） | 远端 → B，同名文件以远端为准，不按修改时间合并 |
| 如何处理远端没有的本地文件 | **即使远程不存在，也保留本地文件**（`Keep local files even if not on remote`） | 保留仅存在于 B 的文件 |

**按文字选择，不按序号。** 若出现「用本设备的文件覆盖服务器数据」、`Overwrite Server`、管理员权限或任何方向不明的提示，立即停下。

### 6.3 打开文件检查

等 B 完成拉取。在 B 打开笔记，再实际打开 PDF 查看内容。核对编号、图片和文字，不能只看文件名。若缺文件、PDF 打不开或内容不对，不要开始双向编辑，保留核验窗口。

<a id="roundtrip"></a>

## 7. 验证两次修改都到达对端

先让两端的笔记一致。每一轮只编辑一端，接收端看到预期内容后再做下一轮。

| 轮次 | 在发送端编辑并保存 | 依次点 `Sync now` 或 `Replicate` | 接收端必须看到 |
| --- | --- | --- | --- |
| A → B | 在 A 笔记末尾加一行 `A 发出 WL-073`，按 `⌘S` | 等几秒，先 A，完成后 B | B 出现 A 的新行 |
| B → A | 在 B 保留上一行，再加一行 `B 回复 WL-073`，按 `⌘S` | 等几秒，先 B，完成后 A | A 同时有两行，B 也保留两行 |

重复练习时换两个全新的标记，避免把已有文字当成新结果。若要核对两端文件是否逐字节一致，在 Mac 终端运行以下只读命令。若改用其他样本，请替换文件名。

```bash
shasum -a 256 "$HOME/test/LiveSync-Test-A/雾灯岛观测日志.md" "$HOME/test/LiveSync-Test-B/雾灯岛观测日志.md"
shasum -a 256 "$HOME/test/LiveSync-Test-A/附件/雾灯岛观测卡.pdf" "$HOME/test/LiveSync-Test-B/附件/雾灯岛观测卡.pdf"
```

比较每条命令输出的两行摘要。笔记两行应相同，PDF 两行也应相同。若只是在已有环境日常同步，到此结束，无需再次生成回执。

<a id="finish"></a>

## 8. 回到核验窗口，完成四项验收

1. 确认 A、B 都打开过指定文件，两个方向的标记都到达。回到**菜单 3 的核验窗口**，在「完成第二端拉取……后，按回车」处按一次回车。
2. 程序逐条提问。每题按实际情况输入 `y` 或 `n`，再按回车。不确定时留空表示未验证。不要一次粘贴一串答案。

   | 顺序 | 核对内容 |
   | --- | --- |
   | 1 | 两端插件是否均为 1.0.53 |
   | 2 | A 是否经「远程配置 → Saved connections」建立连接。若不同，记录实际按钮顺序 |
   | 3 | B 在接入前是否为空，并通过 Setup URI 完成拉取 |
   | 4 | 是否在 B 打开了指定笔记 |
   | 5 | 是否在 B 打开了指定附件 |
   | 6 | A 的新内容是否出现在 B |
   | 7 | B 的新内容是否出现在 A |
   | 8 | Obsidian 两端是否只用了成员账号。终端核验使用 ① 不算客户端使用管理员 |

3. 等程序显示「Gate 0 程序判定」。逐项确认首传和双向修改有证据、操作者确认客户端仅用成员账号、全窗库级 `DELETE` 为 0、完整 `_security` 前后一致。任何一项失败或未验证都不能当作通过。
4. 核验程序会在服务器的试验目录生成 `receipt.txt`。已有回执不能再次核验同一轮。本次环境用 root 身份运行，回执位置为 `/root/.gate0/gate0-obsidian/receipt.txt`。只保留脱敏回执，不保存终端录屏、请求正文或原始日志。
5. 核验完成后可以关闭核验窗口。希望继续练习就保留隧道，日后按第 1 节重连。停容器、清卷、删目录须另行确认具体目标和影响。**不要通过重新初始化来清理现场。**

完成这四项只表示此版本的非管理员首次上传和空副本拉取已验证。实际设备、手机 HTTPS、自动同步及大库迁移按[实施手册 §5.1](obsidian-livesync-guide.md)另验。实测边界见[设计 §4.5](../specs/2026-12-04-obsidian-sync-deploy-design.md)。

<a id="help"></a>

## 9. 常见提示和下一步

| 现象 | 怎么处理 |
| --- | --- |
| `口令至少 12 个字符` | 本次尚未创建容器。重新打开启动器选 1，用户名直接回车，口令①用足够长的新测试密码 |
| 成员口令不一致、太短或与管理员相同 | 确认是输口令时被拒。重新选 1，依次输入 ①、②、②。粘贴第一组后要重新复制第二组 |
| 已有同名资源、目录或端口冲突 | 保留现场。若是已初始化的当前试验，选 2。若为半途失败，先核查状态，不重跑 1、不删除数据 |
| 指纹不匹配、SSH 认证失败 | 停止连接。从云控制台核对实例、登录用户和主机公钥指纹。不要关闭主机身份校验，也不要把 SSH 密码填进 CouchDB |
| `curl` 显示 `000` | 没收到 HTTP 响应。先看终端有无 `init 完成`，再看是否出现「隧道已验证」。已初始化且仅隧道中断时选 2。若仍失败，管理员按附录检查容器与监听 |
| 匿名 `401`，但连接测试也报 `401` 或 `403` | 匿名 401 正常。成员登录失败时核对库名、`sync-gate0` 和口令②。不要尝试填写 ① 或给成员加管理员权限 |
| 找不到快速设置 | 按 `⌘,` 搜索「启用 LiveSync」。设置搜索与 `⌘P` 命令面板是两个入口 |
| 左侧按钮找不到，或不记得命令名 | 按[日常按钮与排障](obsidian-livesync-guide.md#desktop-controls)打开功能区、核对置顶项。仅检查界面时点 `Show log`，不要点 `Replicate` |
| `Active` 但 `Sync now` 没反应 | 在 `Show log` 看最近一次操作。若有 `application initialisation has not completed`，按 §4.4 启用并普通重启。仅重载但没有启用可能仍无效 |
| 初次连接显示缺少同步参数，或没有远端文档可校验 ID | 新空库可能出现。看后续是否成功创建参数、出现 `Replication completed`，再看首传核验。不要手工写入版本文档 |
| Setup URI 无效、解锁失败 | 检查两端时钟、有效期及口令④。必要时在 A 重新导出，再在空 B 导入。不要发 URI 给别人排查 |
| B 未出现 PDF 或改动 | 先确认同一测试连接和隧道。手动模式要发送端先同步、接收端后同步。仍不成功则停止编辑，只记录脱敏错误，不执行重建 |
| 核验窗口退出 | 确认是否已有回执。已有回执直接查结果。B 已接入时不能补做「B 接入前」的首传取证，缺证据应保留现场并另约新试验 |

<a id="manual"></a>

## 附录 · 没有本机启动器时怎么操作

这部分给管理员。先确认获准的测试主机、SSH 账号和窗口。专用启动器已可用的读者不需要执行附录。**在已有环境上只需要重连时，跳到 C。**

### A. 新主机准备

**确认 SSH 身份。** 在云控制台核对实例，通过网页终端执行 `id -un` 和 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub -E sha256`。前者显示登录用户，后者显示主机指纹。密钥注释不能用来判断登录用户。确认实例已绑定密钥对，私钥只留在 Mac，文件权限设为 `0600`。

如果已有受信任的 SSH 别名，可以用它替换后文的 `gate0-host`。否则在 Mac 的 `~/.ssh/config` 中新增以下主机段。先替换所有尖括号占位符，避免与现有别名重名。

```sshconfig
Host gate0-host
    HostName <已授权测试主机的地址>
    User <网页终端核对的登录用户>
    Port <已核实的SSH端口>
    IdentityFile <Mac上的私钥绝对路径>
    IdentitiesOnly yes
    ForwardAgent no
    HostKeyAlgorithms ssh-ed25519
```

在 Mac 执行 `ssh -o StrictHostKeyChecking=ask gate0-host`。首次连接仅在指纹和控制台一致时确认。若已有记录发生变化，停止连接并重新核实主机身份。此后示例都使用 `StrictHostKeyChecking=yes`。

若 SSH 日志明确指出家目录权限不安全，由登录用户在控制台执行 `stat -c '%a %U:%G %n' "$HOME" ~/.ssh ~/.ssh/authorized_keys`。仅当家目录属主正确且权限确为 `0757` 时，经管理员确认后用 `chmod o-w "$HOME"` 修正为 `0755`，不要递归修改。

**检查服务器。** 在服务器检查 `python3 --version`、`sudo docker version` 和 `sudo docker compose version`。已有 Docker 和 Compose v2 就跳过安装。全新 Ubuntu 24.04 主机仅在已获安装授权时执行以下命令。

```bash
sudo apt-get update
sudo apt-get install --no-install-recommends docker.io docker-compose-v2
sudo systemctl enable --now docker
sudo docker version
sudo docker compose version
```

在服务器检查项目归属和端口。已有项目不要覆盖。已在运行的环境应只发布 `127.0.0.1:15984 → 8080`，不应出现把 `5984` 映射到宿主机的箭头。容器内部显示 `5984/tcp` 属正常现象。

```bash
sudo docker ps -a --filter label=com.docker.compose.project=gate0-obsidian --format '{{.Names}} {{.Status}} {{.Ports}}'
sudo ss -lnt 'sport = :15984 or sport = :5984'
```

### B. 仅全新试验，准备受控入口并初始化

使用本仓库的 [gate0_admin.py](../tests/gate0_admin.py)。本次腾讯云服务器使用内网镜像源，入口 `run.py` 只将两个镜像引用替换为已核对的摘要。下面是等效的手工操作，适用于能访问该镜像源并支持 `sudo -n` 的获准空白主机。不要对现有项目重复执行。

**第一步，在 Mac 传输隔离脚本。** 打开一个本地终端，进入仓库根目录。执行 `shasum -a 256 tests/gate0_admin.py`。本版 SHA-256 应为 `b843f4b391720784b6c6b3451c9f614f3767bde45114e5d46545bad372f953b5`。不匹配时停止，先核对交付版本。

以下命令在新主机创建私有目录并仅传输这个脚本。若目录已存在或命令报错，停止操作。

```bash
ssh -T -o StrictHostKeyChecking=yes gate0-host \
  'sudo -n mkdir -m 0700 /opt/obsidian-gate0-15a85bf &&
   sudo -n tee /opt/obsidian-gate0-15a85bf/gate0_admin.py >/dev/null &&
   sudo -n chmod 0600 /opt/obsidian-gate0-15a85bf/gate0_admin.py' \
  < tests/gate0_admin.py
```

**第二步，在服务器固定测试镜像。** 回到服务器终端。执行 `sudo sha256sum /opt/obsidian-gate0-15a85bf/gate0_admin.py`，确认与上一步完全一致。仅在新建的私有目录内创建以下入口。整段复制到服务器终端，最后的 `PY` 必须独占一行。脚本不含凭据，已有文件时拒绝覆盖。

```bash
sudo -H /bin/bash -c 'set -Ce; umask 077; cat > /opt/obsidian-gate0-15a85bf/run.py' <<'PY'
import sys
sys.path.insert(0, "/opt/obsidian-gate0-15a85bf")
import gate0_admin as gate
gate.COUCHDB_IMAGE = "mirror.ccs.tencentyun.com/library/couchdb@sha256:ccea1e8035bf7afd68336e24056a1ca9c1c46d7abe42da686322c0ac7218e5c2"
gate.CADDY_IMAGE = "mirror.ccs.tencentyun.com/library/caddy@sha256:c3d7ee5d2b11f9dc54f947f68a734c84e9c9666c92c88a7f30b9cba5da182adb"
if __name__ == "__main__":
    raise SystemExit(gate.main())
PY
```

**第三步，在服务器初始化。** 在服务器交互终端运行下列命令，按第 3 节的 ①、②、② 顺序输入临时口令。口令不要写进命令、脚本或环境文件。等显示 `init 完成` 再去 C。若镜像源不可达，停止并核对网络及批准的镜像源，不能改用 `latest`。

```bash
sudo -H /usr/bin/python3 -IB /opt/obsidian-gate0-15a85bf/run.py init
```

### C. 在 Mac 建立隧道

在 **Mac** 单独开一个终端。运行后即使没有文字也要保留窗口，再从另一个 Mac 终端运行第 1 节的 `curl`。确认 SSH 进程未退出且匿名访问返回 401 后，再按第 4 节接入 A。已有环境仅重连时直接回到第 1 节第 5 步。

```bash
ssh -N -o StrictHostKeyChecking=yes -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
  -L 127.0.0.1:15984:127.0.0.1:15984 gate0-host
```

### D. 在 A 首传后启动核验

在 **Mac** 新终端中执行下列命令，保持隧道窗口开启。按第 5 节输入 ① 并等到首传通过。按第 6～8 节完成 B 拉取、双向修改和回执。核验与初始化必须使用同一项目、主机、执行身份和工作目录。

```bash
ssh -t -o StrictHostKeyChecking=yes gate0-host \
  'sudo -H /usr/bin/python3 -IB /opt/obsidian-gate0-15a85bf/run.py verify'
```

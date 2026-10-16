# Flowmory 本地备份与离线恢复 / Local backup and offline recovery

本地备份、导出、恢复和离线恢复器免费。安装好 Flowmory 后，本地操作无需钱包或互联网。独立恢复器只需一个已安装的现代桌面浏览器，无需安装 Flowmory、Python 或插件。

## 先保存三样东西

1. **备份文件**：`Flowmory-snapshot.json`。在「本地备份」中创建快照后，点击「下载快照」。仅在原电脑里保存快照不能防止原电脑损坏。
2. **恢复码**：首次初始化保险库时显示。它是这份保险库数据的解密秘密，不是钱包助记词。单独保管，例如密码管理器或纸质记录，不要与唯一的备份副本一起丢失。
3. **离线恢复器**：点击「下载离线恢复器」，保存 `Flowmory-Recovery.html`。这是实际程序文件，不是网页快捷方式。它不包含你的数据和恢复码；可以复制到另一台电脑。

建议在丢失设备之前，用下载的文件做一次离线恢复练习。后续快照使用原保险库的恢复码；重新创建保险库会生成另一组密钥。

## 在 Flowmory 内备份

1. 启动已安装的本地 Flowmory，打开它显示的本地地址。
2. 进入「本地备份」，点击「开启本地访问」。这只在本机建立临时访问会话，不连接钱包。
3. 首次使用点击「初始化加密保险库」，保存显示的恢复码。已有保险库则输入原恢复码并「解锁保险库」。
4. 点击「创建加密备份」，等待保存成功。
5. 点击「下载快照」，把下载文件复制到外置盘或其他独立位置。再保存离线恢复器。

本地会话一小时后到期；需要时锁定后重新开启访问。重新开启不会删除已保存的备份。锁定会清除页面中的恢复码和解密句柄。

## 在另一个 Flowmory 工作区恢复

1. 在目标电脑启动一个新的 Flowmory 工作区，进入「恢复备份」，点击「开启本地访问」。
2. 点击「导入快照」，选择保存的 `Flowmory-snapshot.json`。
3. 输入该快照的原恢复码。**无需先初始化新保险库。**
4. 点击「准备并验证恢复」。此时先在暂存目录解密和校验，不会直接启用。
5. 检查结果，再点击「确认启用」。启用会更新目标工作区，建议先用空白工作区。
6. 在“添加工具”中预览并确认目标项目的配置，再打开实际 AI 工具检查恢复内容。恢复不会自动改写旧电脑记录中的项目。界面的“已启用”不代表 AI 工具已经读取。

新备份不包含本机登录状态和用户身份标记；导入含旧电脑身份标记的旧备份时，校验原内容后保留目标电脑的身份，避免换设备后锁死。

## 密钥保护与中断处理

新保险库默认使用原生 macOS Keychain。系统存储或读回失败会明确拒绝初始化，不会把根密钥退回本地明文文件。访问旧保险库时，先验证系统读回，再迁移该旧文件条目；迁移中断会保留原条目供重试，历史副本不会被自动清除。

系统存储不可用时，明确输入正确恢复码可仅在当前内存会话解锁；界面会提示锁定或重启后再次输入恢复码。直接导入恢复和独立离线恢复器不依赖 Keychain。当前原生新建保险库仅支持 macOS；其他系统仍可使用离线恢复器。

恢复激活先准备完整新目录，再写事务日志并交换目录。运行中失败会回滚；进程被终止后，在下一次 API 请求或恢复接续准备前恢复。若提交持久性无法确认，会显示“需要复核”，不会声称已经回滚。目标电脑的身份、登录、本地保险库元数据和演示配置会保留；这些机器专属文件不计入“已恢复文件”数量。

激活期间请先停下其他会写入该 runtime 的 AI 工具或进程。旧数据保留在 `.restore-transactions/恢复作业ID/previous`；该目录与暂存目录是本地明文，请按个人数据保护。进程重启后，尚未启用的内存作业需要重新准备；已经启用的任务有独立激活回执。

真实接续的评审命令与证据范围见 README 的 `prepare-restored-app` 说明及 [VERIFICATION.md](VERIFICATION.md)。运行数据快照不包含任意项目源码；目标项目代码需通过自己的版本库等方式准备。

## 没有 Flowmory，也能离线解密

1. 把备份文件、离线恢复器和恢复码带到目标电脑。恢复码单独取出输入即可。
2. 断开互联网。用现代桌面 **Chrome 或 Edge** 打开 `Flowmory-Recovery.html`；可双击，或在浏览器的“打开文件”中选择它。
3. 选择 `Flowmory-snapshot.json`，输入恢复码，点击解密按钮。也支持原始 `.flowmory3` 加密包。
4. 等待解密、归档路径、清单和逐文件哈希校验完成。
5. 点击下载恢复文件，得到 `.tar.gz` 归档。
6. 在新文件夹里解压。macOS 可用归档实用工具；其他系统使用支持 `.tar.gz` 的解压程序。

导出结果是普通文件，包含 `snapshot_manifest.json` 和快照中选取的 `wiki/`、`projects/`、`state/`、`raw/` 内容。Markdown 和 JSON 文件可用文本编辑器打开，也可自行迁移到其他软件。恢复器不会覆盖原备份，不会启动 Flowmory，不会配置 AI 工具，也不会自动启用一个工作区。解密后的文件是明文，请按个人数据保管。

## 出错时

| 提示或情况 | 处理方法 |
| --- | --- |
| 恢复码格式错误或解密失败 | 检查是否完整复制了该保险库的恢复码；钱包地址、钱包助记词和别的保险库恢复码都不能替代 |
| 快照损坏、校验失败 | 从另一份备份副本重试；不要把校验失败的文件当成恢复成功 |
| 浏览器缺少所需能力 | 使用支持 Web Crypto、HKDF、AES-GCM 和 DecompressionStream 的现代桌面 Chrome/Edge；程序会显示能力缺失 |
| 页面仍显示旧结果 | 重新选择文件或修改恢复码会清除旧的可下载结果；重新解密 |
| 只有恢复码，没有备份文件 | 恢复码不包含记忆内容，无法重建丢失的文件 |
| 有备份文件，但恢复码和其他可用密钥都丢了 | 无法解密；钱包登录或链上凭证不能找回密钥 |

当前支持 Format 3；加密包上限 16 MiB，JSON 文件上限 24 MiB，展开后的 tar 归档上限 128 MiB。新快照最多包含 19,999 个数据文件；离线恢复器最多接受 20,000 个文件/目录条目（含清单）。超过限制会拒绝，不会只恢复一部分。示意演示导出的 JSON 不是实际快照，不能导入。备份是 Flowmory 选定的运行数据，不是整台电脑、全部项目代码或 AI 账号。文件头保留少量可读元数据；归档内容经过加密。

兼容字节 `LWM1`（恢复码前缀）、`LWM3`（密文包标识）、HKDF 与 AAD 常量是既有格式的一部分，不能随品牌改名而修改。恢复码携带完整根密钥，包内含盐、随机数和封装的数据密钥，因此拥有文件与恢复码即可独立解密。

## English quick guide

**Back up:** Local backup → Enable local access → Initialize encrypted vault
(or unlock with the existing recovery code) → save the recovery code separately
→ Create encrypted backup → Download snapshot → Download offline recovery tool.
Keep an independent copy of the snapshot outside the original computer.

**Restore in Flowmory:** Restore backup → Enable local access → Import snapshot
→ enter the original recovery code → Prepare & verify restore → inspect →
Confirm & activate. A new vault is not required. Native AI-tool readback is a
separate check.

**Restore without Flowmory:** disconnect the internet, open the saved
`Flowmory-Recovery.html` in modern desktop Chrome/Edge, select the snapshot,
enter the recovery code, decrypt, and download the verified `.tar.gz` archive.
Extract it into a new folder. No wallet, account, server, Python, extension or
Flowmory installation is required. The archive contains ordinary files; it does
not automatically activate a workspace. Keep decrypted content private.

All three items should be saved in advance: snapshot file, separately stored
recovery code, and recovery HTML. Missing ciphertext cannot be recreated from a
code, and missing keys cannot be recreated from a wallet address. Package/JSON/
expanded-tar limits are 16/24/128 MiB. New backups allow 19,999 data files;
offline recovery allows 20,000 file/directory entries including the manifest.
New exports omit machine identity; legacy activation preserves the target's
trusted identity after validating the source snapshot. The offline tool supports Format 3 exports,
not the illustrative walkthrough's JSON. Browser and clean-environment evidence
are recorded in [VERIFICATION.md](VERIFICATION.md).

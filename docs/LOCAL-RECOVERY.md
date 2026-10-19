# Flowmory 本地备份与离线恢复 / Local backup and offline recovery

本地备份、导出、恢复和离线恢复器免费。安装好 Flowmory 后，本地操作无需钱包或互联网。独立恢复器只需一个已安装的现代桌面浏览器，无需安装 Flowmory、Python 或插件。

**平台范围：原生新建保险库使用 macOS Keychain，当前网关及评审演示在 macOS 验收。Linux 网关尚未验收；恢复事务模块依赖 POSIX `fcntl`，当前原生 Windows 不能运行该网关路径。** 独立 HTML 恢复器不加载 Python 网关，属于另一条浏览器恢复路径；已有实测范围见 [VERIFICATION.md](VERIFICATION.md)。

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
6. 在“恢复项目绑定”中选择来源项目、本机现有目录和工具，预览并确认配置后，再打开实际 AI 工具检查恢复内容。恢复不会自动改写旧电脑记录中的项目。界面的“已启用”不代表 AI 工具已经读取。
7. 服务重启后，重新开启本地访问，在“恢复作业与读回证据”中选择已保存作业。人工报告、原生读回和事务历史分别显示。

新备份不包含本机登录状态和用户身份标记；导入含旧电脑身份标记的旧备份时，校验原内容后保留目标电脑的身份，避免换设备后锁死。

## 密钥保护与中断处理

新保险库默认使用原生 macOS Keychain。系统存储或读回失败会明确拒绝初始化，不会把根密钥退回本地明文文件。访问旧保险库时，先验证系统读回，再迁移该旧文件条目；迁移中断会保留原条目供重试，历史副本不会被自动清除。

系统存储不可用时，明确输入正确恢复码可仅在当前内存会话解锁；界面会提示锁定或重启后再次输入恢复码。直接导入恢复和独立离线恢复器不依赖 Keychain。这个降级方式不代表 Linux/Windows 网关已获得跨平台支持；独立恢复器的浏览器能力与实测范围需单独确认。

网关解锁的密钥句柄随原登录会话到期（登录后一小时），临近到期再解锁不会续期。退出会清除该会话历次解锁的全部缓存；即使没有后续请求，后台定时器也会清除已到期项。直接关闭页面不等于退出，但缓存仍有到期限制。删除缓存引用不代表 Python 内存已经物理擦除，也不会取消已经取得密钥的进行中操作。

恢复激活先准备完整新目录，再写事务日志并交换目录。运行中失败会回滚；进程被终止后，在下一次 API 请求或恢复接续准备前恢复。若提交持久性无法确认，会显示“需要复核”，不会声称已经回滚。目标电脑的身份、登录、本地保险库元数据和演示配置会保留；这些机器专属文件不计入“已恢复文件”数量。

Flowmory 的读写入口共用运行目录事务锁；激活期间仍请停下绕过该锁直接写入 runtime 的其他进程。进程重启后，先让受保护的请求完成事务恢复，再继续外部工具。准备后的作业保存在本机事务目录，保持暂存目录后可从作业列表续接；已经启用的任务另有激活回执。设计与验收标准见 [RESTORE-CONTINUITY.md](RESTORE-CONTINUITY.md)。

**明文落盘：** 以下路径均相对于运行数据根目录：`.restore-staging/恢复作业ID` 是解密后的待恢复快照；`.restore-transactions/恢复作业ID/incoming` 是准备启用的新目录；`.restore-transactions/恢复作业ID/previous` 保留原目标数据。当前活动运行数据同样是明文。暂存及事务目录的 `0700` 权限限制其他系统用户访问，**不等于加密**，无法防止同一系统用户的恶意程序或管理员读取。请选个人专用、非共享、非云同步的运行目录，并保护磁盘及其备份；磁盘加密也不保护已登录用户可读取的文件。

当前没有自动保留期或安全擦除机制。**不要直接删除事务目录或 `.restore-transaction.json`**：中断或提交状态不确定时，它们可能是恢复所必需的。若只放弃了一次“准备”，请先停下网关和其他写入进程，确认没有待恢复的激活日志并保存所需副本后，再仅移除该作业的暂存目录。普通删除不保证安全擦除，也不会删除文件系统快照或云端历史副本。完整[威胁边界](../README.md#threat-boundaries)见 README。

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

GCM 认证标签校验封装密钥和密文完整性，并认证用作 AAD 的文件头；导出包的 SHA-256 用于检查密文包是否一致；清单中的逐文件 SHA-256 用于解包后及启用前检查内容。这些校验不能证明作者身份、AI 工具已读取数据或存在链上交易。恢复码携带根密钥，拥有快照和恢复码的人可以解密，因此请分开保管。

兼容字节 `LWM1`（恢复码前缀）、`LWM3`（密文包标识）、HKDF 与 AAD 常量是既有格式的一部分，不能随品牌改名而修改。恢复码携带完整根密钥，包内含盐、随机数和封装的数据密钥，因此拥有文件与恢复码即可独立解密。

## English quick guide

**Platform scope:** new vault creation and the accepted gateway/demo path use
macOS. Linux gateway acceptance is pending; POSIX `fcntl` prevents native
Windows gateway operation. Session-only unlock does not remove these limits.
The standalone HTML tool is a separate browser-only recovery path; recorded
browser/platform acceptance is in [VERIFICATION.md](VERIFICATION.md).

**Back up:** Local backup → Enable local access → Initialize encrypted vault
(or unlock with the existing recovery code) → save the recovery code separately
→ Create encrypted backup → Download snapshot → Download offline recovery tool.
Keep an independent copy of the snapshot outside the original computer.

Gateway key handles expire with their issuing session (one hour after login).
Logout clears that session's repeated unlocks; an idle-expiry timer also drops
expired cache entries. Closing the page is not logout. Dropping references does
not guarantee Python memory zeroization or cancel in-flight operations.

**Restore in Flowmory:** Restore backup → Enable local access → Import snapshot
→ enter the original recovery code → Prepare & verify restore → inspect →
Confirm & activate. A new vault is not required. Native AI-tool readback is a
separate check.

Then use **Restored project binding** to select the source project, current
directory and tool; preview and confirm before writing configuration. After a
service restart, renew local access and select the persisted restore job.
Manual reports, native readback and transaction history remain separate.

**Restore without Flowmory:** disconnect the internet, open the saved
`Flowmory-Recovery.html` in modern desktop Chrome/Edge, select the snapshot,
enter the recovery code, decrypt, and download the verified `.tar.gz` archive.
Extract it into a new folder. No wallet, account, server, Python, extension or
Flowmory installation is required. The archive contains ordinary files; it does
not automatically activate a workspace. Keep decrypted content private.

**Plaintext:** active runtime data, `.restore-staging/JOB`, and activation's
`.restore-transactions/JOB/incoming` and `previous` are not encrypted at rest.
Owner-only `0700` staging/transaction permissions are not encryption. Use a
private runtime outside shared/cloud-synced folders. Stop other writers during
activation and complete guarded recovery after a restart before resuming hosts.
Do not delete journals or transaction directories while activation is pending
or uncertain. To discard an abandoned preparation, stop all runtime writers,
confirm no activation journal is pending, preserve needed copies, and remove
only that job's staging directory. Automatic retention and secure erasure are
not implemented; ordinary deletion does not erase backup/history copies.

All three items should be saved in advance: snapshot file, separately stored
recovery code, and recovery HTML. Missing ciphertext cannot be recreated from a
code, and missing keys cannot be recreated from a wallet address. Package/JSON/
expanded-tar limits are 16/24/128 MiB. New backups allow 19,999 data files;
offline recovery allows 20,000 file/directory entries including the manifest.
New exports omit machine identity; legacy activation preserves the target's
trusted identity after validating the source snapshot. The offline tool supports Format 3 exports,
not the illustrative walkthrough's JSON. Browser and clean-environment evidence
are recorded in [VERIFICATION.md](VERIFICATION.md).

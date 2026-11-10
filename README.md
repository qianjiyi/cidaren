# cidaren

词达人 Windows 网页工具，支持班级任务、自学任务和本地词库。

## 下载与安装

1. 安装 [Git for Windows](https://git-scm.com/downloads/win)、[Miniconda](https://www.anaconda.com/docs/getting-started/miniconda/install) 和电脑版微信。
2. 点击仓库右上角 **Fork**，复制到自己的 GitHub 账号。首次初始化需要向自己的仓库写入备份，请使用 Git 克隆。
3. 在 PowerShell 中运行，将 `你的GitHub用户名` 换成自己的用户名：

```powershell
git clone https://github.com/你的GitHub用户名/cidaren.git
cd cidaren
.\安装依赖.bat
```

## 首次启动

在项目目录的 PowerShell 中运行，将用户名和邮箱换成自己的 GitHub 信息，并按登录提示完成授权：

```powershell
git config --local user.name "你的GitHub用户名"
git config --local user.email "你的GitHub邮箱"
git credential-manager github login
.\词库管理.bat migrate
.\点我启动.bat
```

以后直接双击 **点我启动.bat**。浏览器会自动打开，也可访问 [http://127.0.0.1:5001](http://127.0.0.1:5001)。运行期间保持启动窗口打开。

## 使用

1. 在网页点击 **获取 Token**，首次使用按提示完成证书配置。
2. 在电脑微信中打开词达人学生端，等待网页提示鉴权成功。
3. 进入 **班级任务** 或 **自学任务**，选择任务并点击 **启动**；学习任务也可选择 **循环**，测试任务仅支持单次执行或继续。
4. 在任务面板查看状态和日志，点击 **停止** 结束任务。
5. 退出程序时，在启动窗口按 `Ctrl+C`。

需要大模型辅助时，在网页 **配置中心** 填写接口地址、模型名称和 API Key。

许可证：[LICENSE](LICENSE) · [第三方声明](THIRD_PARTY_NOTICES.md)

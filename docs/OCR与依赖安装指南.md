# OCR 引擎、模型与外部依赖安装指南

本软件本体**不内置、不分发**任何第三方闭源程序、OCR 模型权重或商业字体文件。以下列出各可选模块的**官方获取地址、推荐配置与安装步骤**，便于在任意新电脑上快速配齐并稳定使用。

---

## 一、快速选型：我该用哪条目录识别路线？

| 你的 PDF 类型 | 推荐路线 | 是否需要额外安装 | 速度与效果 |
| :--- | :--- | :--- | :--- |
| **已有文字层**（现代电子版、或已用 Acrobat / 扫描工具做过 OCR 的横排/竖排书） | **内置本地文字层** | **不需要**（开箱即用） | 秒级完成，自动支持竖排双栏与中文页码 |
| **纯扫描件，不想折腾本地显卡环境** | **云端 OpenAI 兼容 API** | 只需填入 API Key | 稳定准确，支持横排与竖排古籍，按量计费极低 |
| **纯扫描件，想完全离线免费跑（中文/中英/古籍）** | **本机 PaddleOCR-VL-1.6** | 需安装 Python 环境与模型权重 | 8 GB 显存 GPU 跑 vLLM 服务约 3–8 秒/页；CPU 约 1–3 分钟/页 |
| **纯扫描件，日文或传统繁体竖排古籍** | **本机 NDLOCR-Lite** | 需安装 NDLOCR-Lite | 日本国会图书馆开源，专注竖排古籍版面 |

---

## 二、云端 API 配置（最省事推荐）

适用于任何兼容 OpenAI Chat Completions 接口的服务商（阿里云百炼 DashScope、OpenAI、DeepSeek、OpenRouter、自建 vLLM 等）。

1. **推荐模型组合（以阿里云百炼 DashScope 为例）**
   - 官网获取 API Key：https://bailian.console.aliyun.com/
   - API 地址（Base URL）：`https://dashscope.aliyuncs.com/compatible-mode/v1`
   - **竖排/古籍读图视觉模型**：`qwen3-vl-plus`（实测对竖排繁体双栏目录识别极稳）
   - **目录 AI 校对与整理文本模型**：`qwen-flash` 或 `qwen-plus`
2. **在软件中配置**
   - 打开「设置 → 目录识别（远程 / AI 校对）」，填入 Base URL、模型名与 API Key，点击「测试连接」显示 200 即完成。
   - **安全说明**：API Key 仅加密保存在本机系统密钥库（Windows DPAPI / macOS Keychain），不会明文写入配置文件。

---

## 三、本机离线 OCR 安装指南

### 1. 百度 PaddleOCR-VL-1.6（Apache-2.0 开源）
- **官方项目主页**：https://github.com/PaddlePaddle/PaddleOCR
- **官方模型下载**：
  - ModelScope（国内推荐）：https://modelscope.cn/models/PaddlePaddle/PaddleOCR-VL-1.6
  - HuggingFace：https://huggingface.co/PaddlePaddle/PaddleOCR-VL-1.6
- **推荐硬件**：NVIDIA 8 GB 以上显存显卡（如 RTX 4060）效果最佳；无独显也可在 CPU 上运行。
- **安装步骤（建议单独建 Python 3.11 虚拟环境）**：
  ```bash
  # 1. 创建独立虚拟环境（示例目录，可自选）
  python3.11 -m venv paddleocr-vl-env
  # 激活环境后安装依赖（GPU 版请按官方指引选择对应 CUDA 版本的 paddlepaddle-gpu）
  pip install paddlepaddle paddleocr paddlex modelscope

  # 2. 下载模型权重到本地目录
  python -c "from modelscope import snapshot_download; snapshot_download('PaddlePaddle/PaddleOCR-VL-1.6', local_dir='./PaddleOCR-VL-1.6')"
  ```
- **进阶加速（强烈推荐，约 3–8 秒/页）**：
  - 参考 PaddleOCR 官方文档，在 Linux / Windows WSL2 中启动 vLLM 推理服务（`paddleocr genai_server --backend vllm --port 8118`），然后在软件「设置 → 本机 vLLM 服务地址」填入 `http://127.0.0.1:8118/v1` 即可。
- **在软件中配置**：
  - 打开「设置 → 目录识别 → 本机 OCR」，分别选择上述虚拟环境的 `python` 路径与模型目录，点击「检测本机 OCR 环境」确认绿色通过。

### 2. 日本国立国会图书馆 NDLOCR-Lite（CC-BY-4.0 开源，专注日文/竖排古籍）
- **官方项目主页**：https://github.com/ndl-lab/ndlocr-lite
- **安装步骤**：
  ```bash
  git clone https://github.com/ndl-lab/ndlocr-lite.git
  cd ndlocr-lite
  python3.11 -m venv .venv
  # 激活环境后按仓库 README 安装依赖：
  pip install -r requirements.txt
  ```
- **在软件中配置**：在「设置 → 目录识别 → 本机 OCR」中指定 NDLOCR-Lite 的 Python 解释器路径，点击「检测本机 OCR 环境」验证即可。

---

## 四、EPUB → A4 学术 PDF 依赖与开源字体推荐

### 1. Calibre（可选，仅 EPUB 转 PDF 需要）
- **官方下载地址**（GPL-3.0 开源免费）：https://calibre-ebook.com/download
- 安装后软件会自动检测系统默认安装路径下的 `ebook-convert`（Windows / macOS 均支持），也可在「设置 → EPUB → A4 PDF」中手动指定。

### 2. 推荐免费开源中文字体（本软件不附带字体文件）
为了获得接近传统学术出版物的排版观感且无商用版权顾虑，推荐下载以下开源字体并安装到系统：
- **正文宋体**：[思源宋体 (Noto Serif CJK)](https://github.com/notofonts/noto-cjk/tree/main/Serif) 或 [朱雀仿宋 / 寒蝉宋体]
- **标题黑体**：[思源黑体 (Noto Sans CJK)](https://github.com/notofonts/noto-cjk/tree/main/Sans)
- **引文/楷体**：[霞鹜文楷 (LXGW WenKai)](https://github.com/lxgw/LxgwWenKai/releases)

安装字体到操作系统后，在软件的「EPUB → 学术 PDF」界面中直接下拉选择即可；如您本地已合法授权其他字体，亦可自由选用。

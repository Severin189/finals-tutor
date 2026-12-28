# Finals Tutor · 期末复习助手

**把课件、录播、教材和往年卷一起交给 AI，先看逐章考点，再决定从哪一题开始。**

适用于数学、统计、物理、工科和计算机课程。即使没听过课，也可以从概念和符号开始，跟着推导、算例和变式学会解题。随时可以跳过已经会的部分，或者只问一道题、一个符号、某一步推导。

## 怎么开始

选一行安装即可。安装后启用技能，新开会话，发「期末复习」和课程资料。

| 我在用 | 安装方法 |
| --- | --- |
| **DeepSeek Harness（DSH）桌面版** | 「插件」→「添加插件」，输入 `dsh-plugin-finals-tutor`。使用 DSH 0.4 时需要插件 0.2.3 或更高版本。若仍装到旧版，输入 `dsh-plugin-finals-tutor@0.2.3`，安装并启用后新建对话。 |
| **Claude Code** | 在 Claude Code 中输入 `/plugin install finals-tutor --marketplace Severin189/finals-tutor`。也可将[通用技能包][skill]解压后的 `finals-tutor` 文件夹放入课程项目的 `.claude/skills/`。两种方式选一种。 |
| **Claude 网页版或桌面端** | 下载 [Claude 专用 ZIP][claude]，保留压缩包。在 Claude 的「Plugins」→「Add」→「Upload plugin」上传并启用。旧界面见[多平台说明][guide]。 |
| **Codex** | 用 Codex 打开本仓库，或将[通用技能包][skill]解压后的 `finals-tutor` 文件夹放入课程项目的 `.agents/skills/`。 |
| **Gemini** | 有 Skills 入口时上传 [Gemini 专用 ZIP][gemini]。使用 Gems 时复制[聊天指令][chat]。 |
| **Google Antigravity** | 下载[插件包][agy]，解压后在父目录运行 `agy plugin install ./finals-tutor`。 |
| **普通网页聊天** | 把[聊天指令][chat]复制到会话开头，再附上资料。使用期间受客户端功能和上下文长度限制。 |

[全部下载文件][downloads] · [各平台详细用法、更新与自定义][guide]

## 第一次怎么问

> 期末复习。我没上过这门课，只剩 3 小时。老师说只考第 2、3 章，第 3 章不考证明。我把课件、课堂转写和往年卷一起发给你了。先给我大纲。

整门课复习时，先看三样东西。

1. **逐章目录**　按课程原顺序列出范围内的章、节和独立知识点。沿用原编号，缺号或重号时补上 K01 这类复习编号。
2. **考点与题型**　每个知识点写明遇到什么题、需要掌握到哪一步、优先级和理由。以你明确的考试范围为准。缺页、只看过目录或需要核实的内容会标出来。
3. **推荐路线**　根据先修关系、考试要求和剩余时间安排顺序。时间不够时标出本轮暂缓项，仍保留整份目录。

例如，下面是自拟的第 2 章大纲片段。补充资料或调整路线时，原有考点沿用原编号。

| 章节 | 编号和知识点 | 需要会做什么 | 为什么这样排 |
| --- | --- | --- | --- |
| 2.1 数字特征 | 2.1.1 均值向量 | 给成绩表，按列算平均数并排成向量 | 先学，下一项要用各列均值 |
| 2.1 数字特征 | 2.1.2 样本协方差阵 | 手算矩阵，解释对角线和非对角线 | 课堂明确要求，后面求方差也要用 |
| 2.2 线性组合 | K01 加权和的方差 | 根据权重和协方差阵计算，保留交叉项 | 往年卷出现过计算题，建议练变式 |

拿到大纲后可以直接选一项。

> 讲 2.1.2。我连这些字母都不认识，先说清楚它们代表什么，再带我做题。

中间卡住了，直接打断。

> 刚才把英语成绩翻倍再加 10 分，为什么方差变成四倍，协方差只变成两倍？沿用原来的数字，只讲这一步。

## 可以交给它什么

| 手头有什么 | 常见输入 |
| --- | --- |
| 课件、教材、往年卷、作业 | PDF、PPTX、DOCX。旧版 PPT、DOC 建议先另存为新版格式或 PDF |
| 笔记、课堂转写、字幕 | 直接粘贴文字，或上传 TXT、Markdown、DOCX、SRT、VTT、BCC |
| 课堂录音、视频录播 | MP3、WAV、M4A、MP4、MOV、MKV、WebM 等。有字幕或转写可以一起发 |
| 板书照片、题目截图、扫描件 | 使用支持读图的 AI 助手上传，尽量保留完整题干、图例和公式下标 |
| 程序与算法题 | 粘贴代码，或提供 Python、C、C++、Java 等源文件 |
| 教材或 B 站课程线索 | 书名、作者、ISBN、BV 号或指定分 P 的链接 |

只有课程名也可以先排暂定大纲。能联网时可以核对教材，找到目录、样章或正文会分别说明。

**附件、网页和视频能读到多少取决于客户端与访问权限。** 本地助手可以尝试匹配可读取的 B 站缓存，抽帧和语音转写可能需要额外工具。长课建议提供有权使用的本地文件、字幕或转写。Claude、Gemini 等云端会话只使用当前可访问的材料，不能直接读取电脑上的视频缓存。

## 会得到怎样的讲解

1. **概念与符号**　先讲它是什么、解决什么问题，每个字母或变量从哪里来。
2. **分析与建模**　需要建模时，找出题目里的对象、条件和目标，写成可以求解的形式。
3. **原理与推导**　先用一般符号推导，解释每一步为什么成立，只用已经讲过的知识。
4. **具体演示**　沿同一思路代入数字，或用一组输入逐步追踪程序，再核对结果。
5. **解题方法**　归纳看到哪些条件该想到什么方法、第一笔写什么、哪些公式和性质要记。
6. **例题与变式**　完整复习时先带做 3–4 道，指出条件一变，解法从哪一步开始变。
7. **自主练习**　再给一道可跳过的新题。提交解答后，可以只看提示，也可以要求完整讲解。

数学题重点讲推导和适用条件，工科题把物理意义、方向和单位对应到方程，算法题先讲人的解法，再按考试要求写代码。你指定只讲某一步时就停在那里。

[浏览 8 组试讲](https://github.com/Severin189/finals-tutor/blob/examples/examples/README.md) · [从三份材料排出 40 分钟大纲](https://github.com/Severin189/finals-tutor/blob/examples/examples/materials.md) · [看看如何解释一处卡点](https://github.com/Severin189/finals-tutor/blob/examples/examples/friction.md)

试讲保留早期测试时的实际回答。当前版本增加了分章目录和稳定编号，各平台的具体措辞可能不同。

[downloads]: https://github.com/Severin189/finals-tutor/releases/tag/v0.2.3
[skill]: https://github.com/Severin189/finals-tutor/releases/download/v0.2.3/finals-tutor-skill.zip
[claude]: https://github.com/Severin189/finals-tutor/releases/download/v0.2.3/finals-tutor-claude.zip
[gemini]: https://github.com/Severin189/finals-tutor/releases/download/v0.2.3/finals-tutor-gemini.zip
[agy]: https://github.com/Severin189/finals-tutor/releases/download/v0.2.3/finals-tutor-antigravity.zip
[chat]: https://github.com/Severin189/finals-tutor/releases/download/v0.2.3/finals-tutor-chat.txt
[guide]: https://github.com/Severin189/finals-tutor/blob/main/adapters/使用方式.md

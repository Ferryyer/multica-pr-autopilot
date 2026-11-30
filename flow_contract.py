#!/usr/bin/env python3
"""Generate the decision-level specification. This is not a live dispatcher."""
import json
from manage import ROOT, atomic_json

COMMIT = 'd3a44cac4460f4e0417c3d407baa853de7aa25ff'
UP = f'https://github.com/KKKKhazix/agent-autoloop/blob/{COMMIT}/'
NODES = []


def node(key, layer, title, question, branches, evidence, mechanism, status='specified_not_connected', source='docs/protocol.md'):
    decider = '程序判定并记录'
    if key.startswith('A') and key not in {'A01','A08','A10','A11','A14'}:
        decider = 'Agent 核实业务语义；程序验证范围和回执'
    if key in {'H13','H17'}:
        decider = '业务核验/Agent 建议；程序约束授权，必要时由本人决定'
    if key == 'C06':
        decider = '独立审查 Agent 报问题；程序校验 SHA、轮数和放行条件'
    NODES.append(dict(id=key, layer=layer, title=title, question=question,
        branches=[dict(when=when, next=target, action=action) for when, target, action in branches],
        required_evidence=evidence, decider=decider, mechanism=mechanism, runtime_status=status, upstream_source=UP + source))


def build():
    NODES.clear()
    L = '中台'
    node('H01',L,'事件是否合法','来源、事件编号、类型、对象、发生时间是否符合固定协议？',
        [('合法','H02','生成稳定的事件身份与接收记录'),('非法','REJECT','返回明确错误，不调用模型')],
        ['原始事件摘要或哈希','协议版本','来源配置版本'],'事件适配器')
    node('H02',L,'鉴权是否通过','来源令牌或签名是否有效，且只能代表该来源？',
        [('通过','H03','进入去重'),('不通过','REJECT','记录拒收原因，不派单')],
        ['来源身份','签名验证结果，不记录签名值'],'Multica Webhook 权限与来源适配器','native_available_source_not_connected')
    node('H03',L,'是否为重复投递','同来源和事件编号是否已有接收记录？',
        [('没有','H04','持久化后匹配规则'),('已有且一致','END_NOTHING','返回原接收结果，不重新执行'),
         ('同编号内容变化','RECONCILE','标记冲突供核对；这是本地增加的规则')],
        ['source + external_event_id','已接收内容哈希','原回执'],'原生投递去重 + 业务事件关联表','partial_native', 'kernel/decide.ts')
    node('H04',L,'是否匹配规则','来源和类型能否匹配当前有效的可信规则？',
        [('匹配','H05','保存命中的规则及版本'),('不匹配','END_RECORDED','仅保留事件记录，不调用 Agent')],
        ['可信 rules 版本','匹配的规则编号'],'统一规则适配器')
    node('H05',L,'规则是否暂停','当前规则是否被本人暂停？',
        [('运行中','H06','继续准入'),('暂停','END_RECORDED','记录跳过；恢复不自动补跑，显式补跑须独立去重')],
        ['规则启停状态','跳过事件编号'],'Multica Autopilot 启停与适配器','partial_native')
    node('H06',L,'路由配置是否完整','执行方、目录、Skill、权限、通知策略是否来自可信配置且可用？',
        [('完整','H07','冻结本轮路由配置'),('缺少目标或必要依赖','WAIT_OWNER','准备可独立完成的部分，明确缺口'),
         ('事件试图改路由','REJECT','忽略事件中的目录、权限、执行程序等控制字段')],
        ['agent/runtime UUID','本人目录绑定','Skill 锁定版本','权限配置'],'项目资源 + 固定配置','partial_native')
    node('H07',L,'归入哪个事项','同规则同业务对象是否已有事项和未领取的一轮？',
        [('已有待领取轮次','H08','把新事件并入该轮，不新建重复工作'),('已有运行中事项','H08','归入同一事项，后续一轮等待当前轮结束'),
         ('新事项','H08','创建原事项到 Multica 工单的唯一关联')],
        ['来源/规则/对象关联键','原 issue_id','未消费事件编号'],'业务对象关联与合并适配器',source='kernel/decide.ts')
    node('H08',L,'现在能否领取','事项互斥、组并发、Agent 并发和运行环境容量是否同时允许？',
        [('允许','H09','交给 Multica 入队执行'),('达到上限或同事项在跑','WAIT_QUEUE','保留队列，不启动重复 Agent')],
        ['活动运行记录','各级容量','事项当前执行版本'],'Multica 队列 + 事项关联','partial_native')
    node('H09',L,'派单回执是否明确','是否取得与原事项绑定的 task/run 编号？',
        [('明确','A01','记录 issue/run/事件对应关系'),('明确拒绝','H14','记录原因并分类'),('回执未知','RECONCILE','先查询实际运行，不再次创建任务')],
        ['稳定投递键','issue_id','task_id','投递回执'],'Multica 调度接口','native_available_business_mapping_pending')
    node('H10',L,'执行是否仍然存在','运行心跳、终止回执或最终结果是否明确？',
        [('仍在运行','WAIT_RUNNING','只观察，不重派'),('取得最终结果','H11','验证回执'),
         ('失联且执行状态未知','RECONCILE','通知连接问题并核查，不假定已停止'),('确认已终止且失败','H14','按失败类型决定是否重试')],
        ['task 状态','最后心跳','进程终止或 provider 回执'],'Multica 运行记录 + 对账')
    node('H11',L,'回执格式是否有效','结果、证据、会话和后续动作是否满足约定？',
        [('有效','H12','一次提交本轮结果'),('格式错误且业务结果已保存','WAIT_RECEIPT_REPAIR','只修回执，不重做业务'),
         ('无法恢复有效回执','WAIT_OWNER','保存原业务结果并说明哪些动作尚未生效')],
        ['原始结果','结构化回执','业务动作回执'],'结构化回执适配器')
    node('H12',L,'本轮结果是什么','按失败、取消、提问、复查和完成分别处理，不把本轮结束当成业务完成。',
        [('failed','H14','失败轮次不执行提问/发事件等后续副作用'),('cancelled','END_CANCELLED','保留已有工作并停止后续执行'),
         ('有效 ask','H17','记录剩余工作与待决定范围'),('有效 later','H20','登记到期复查'),
         ('done 或 nothing','H13','核对实际业务完成证据')],
        ['outcome','summary','artifacts','ask/later/events','session 引用'],'业务回执状态机')
    node('H13',L,'业务是否已经完成','原问题是否被对应版本与实际产物证明已完成？',
        [('达到验收','END_DONE','写业务结论并关闭相应事项'),('没有可做且证据充分','END_NOTHING','说明原因并结束本轮'),
         ('尚待 CI/发布等外部结果','H20','保存阶段状态，到事件或时间点再核对'),('证据不足但可继续','H17','判断剩余步骤是否需要本人决定')],
        ['原验收条件','当前版本','实际产物或业务请求结果'],'业务验收器')
    node('H14',L,'失败能否自动重试','是否确认本轮已经失败且重做不会重复有副作用的动作？',
        [('可安全重试的临时失败','H15','增加已确认失败次数'),('需要本人登录或恢复权限','WAIT_OWNER','保留结果，等待本人解除阻塞'),
         ('合并/发送/提交等结果未知','RECONCILE','读回核对，不重放写入'),('外部计算或常驻运维动作','WAIT_OWNER','遵循外部批处理队列与运维控制器边界')],
        ['错误分类','是否实际执行','已有副作用回执','任务种类'],'失败分类器')
    node('H15',L,'失败次数到哪个阶段','只统计同一轮已确认的可重试失败；通知阈值与停止阈值不同。',
        [('第 1–2 次','H16','安静退避'),('第 3 次','H16','发一次失败通知，仍按规则退避'),
         ('第 4–9 次','H16','继续退避，不重复刷通知'),('达到 10 次','WAIT_OWNER','停止自动重试并保留处理记录')],
        ['轮次编号','已确认失败计数','通知去重键'],'重试策略；默认仅适用于已确认且可安全重试的非 GPU 业务',source='kernel/decide.ts')
    node('H16',L,'何时重新派单','是否已到 min(5分钟×2^(次数−1), 60分钟)，且规则仍启用？',
        [('已到且启用','H07','合并期间到来的同事项事件，再入队'),('未到','WAIT_TIMER','结束本轮，等待程序计时'),
         ('本人暂停/取消','END_RECORDED','按当前指令停止，不自动补跑')],
        ['失败次数','not_before','当前规则状态'],'程序计时 + Multica 唤醒')
    node('H17',L,'需要本人决定吗','剩余动作是否已有覆盖本对象、版本和范围的明确授权？',
        [('已有授权且可继续','H20','按授权推进，不重复提问'),('需要新的方向/费用/发送/数据/权限决定','H18','生成具体可审阅问题'),
         ('无剩余动作','END_DONE','记录并结束')],
        ['本人原话与适用范围','已完成/剩余工作','建议与影响'],'权限与业务判断 + 个人决策桥','partial_live_card_bridge')
    node('H18',L,'是否已有相同待决问题','同事项同提议是否已经有有效卡片？',
        [('已有','WAIT_OWNER','复用原卡片，退出 Agent'),('没有','WAIT_OWNER','保存提议、版本和续办资料，发送一次卡片，结束本轮')],
        ['issue_id + request_id','卡片编号','版本','resume_agent','已完成步骤'],'现有个人决策桥','implemented_and_live_tested')
    node('H19',L,'回答是否有效','本人、租户、应用、原消息、事项版本和卡片有效期是否全部匹配？',
        [('同意且有效','H20','记录决定，产生同事项续办事件'),('拒绝且有效','END_CANCELLED','记录拒绝，不执行该提议'),
         ('暂缓且有效','WAIT_OWNER','保留待决定，不定时催问'),('重复点击','END_NOTHING','返回已处理状态'),
         ('身份不符/过期/版本改变','RECONCILE','拒绝旧授权，核对当前事项')],
        ['认证回调','原卡消息','issue revision','原提议哈希'],'现有三选一个人决策桥；自定义多选问题待扩展','implemented_three_choices')
    node('H20',L,'续办与复查是否可启动','路由、事件链层数和原会话状态是否仍有效？',
        [('允许且会话可恢复','H07','沿原事项继续，只做剩余步骤'),('会话不可恢复但执行已明确结束','H07','用持久上下文重建，不声称原会话已恢复'),
         ('可能仍有旧执行','RECONCILE','先核查旧任务'),('事件链超过 8 层','WAIT_OWNER','记录熔断，不继续派发')],
        ['parent_event/事项编号','hops','session 引用','任务执行状态','已完成阶段'],'事项续办适配器 + Multica session/wakeup','native_resume_available_not_business_verified')

    L = 'Agent 执行'
    node('A01',L,'执行前提是否满足','可信任务目录、所选 Skill 和依赖是否实际存在？',
        [('满足','A02','读取本轮固定上下文和适用规则'),('缺少入口/业务配置','WAIT_OWNER','列出可验证的缺口，不执行演示脚本冒充真实业务')],
        ['项目资源','Skill 版本','工具与配置存在性'],'Multica Runtime + 上游 Skill','skills_import_and_binding_in_progress')
    node('A02',L,'读到的是当前原文吗','是否从可信入口重新读取原事件对象，且资料范围、版本和完整性足够？',
        [('当前且充分','A03','引用来源和版本'),('已被新版本替代','END_NOTHING','不处理旧快照，等待或读取新版本'),
         ('可以独立补齐','A02','在原授权范围补齐'),('必须本人恢复','WAIT_OWNER','保留已完成部分和剩余核实步骤')],
        ['原文链接或业务编号','读取时间','revision/hash','截断和附件读取范围'],'上游反馈/网站/摘要 Skill')
    node('A03',L,'是否已经有人处理或做完','最新业务状态和本轮已有回执是否表明工作已完成或被接手？',
        [('已完成且无新补充','END_NOTHING','不重复修复或发送'),('他人处理中','END_RECORDED','保留状态，按认领规则等待'),
         ('需要继续','A04','沿原事项推进')],
        ['业务认领状态','已完成动作回执','新补充内容'],'原业务系统 + 事项状态')
    node('A04',L,'目标与验收明确吗','任务对象、允许范围、最终产物和验收条件是否已明确？',
        [('明确','A05','形成最小执行计划'),('可自行查明','A02','查询真实环境'),('需本人裁定','H17','准备具体选项，避免泛泛求确认')],
        ['可信项目说明','真实基线','原始目标'],'leader Skill；仅定义任务，不自动创建全局 Goal')
    node('A05',L,'既有决定是否适用','以往同意或拒绝是否明确覆盖本次对象和动作？',
        [('覆盖本次','A06','沿用范围，不再次打断本人'),('仅是历史相似案例','A06','作为资料，不扩张授权'),
         ('本人已经撤销','H17','按新决定处理')],
        ['原工单决定','有效范围','撤销或更新记录'],'已有决定记录；跨事项决策检索待接入','partial_issue_decisions')
    node('A06',L,'现在需要本人定吗','下一步是否涉及尚未授权且不可自行判断的方向、费用或副作用？',
        [('不需要','A07','继续执行'),('需要','H17','先完成已授权准备，再给具体提议')],
        ['下一动作','已有授权','影响和备选方案'],'业务判断 + 固定执行权限')
    node('A07',L,'这件事需要改代码吗','原问题是否需要产品代码或配置变更才能解决？',
        [('需要','A08','进入开发路径'),('不需要','A12','使用对应业务工具直接处理')],
        ['问题复现或业务分析','目标仓库与范围'],'Agent 判断')
    node('A08',L,'工作目录是否可安全编辑','是否拥有本任务隔离工作区，原有未提交内容是否得到保留？',
        [('已有隔离工作区','A09','记录基线提交'),('可按项目规则建立 worktree','A08','创建独立工作区，不清理原目录'),
         ('目标未绑定或无法隔离','WAIT_OWNER','保留现场，说明实际缺口')],
        ['git status','base SHA','worktree 所有权'],'Multica 项目资源与原生 worktree','native_available_project_not_bound')
    node('A09',L,'实现是否仍在本次范围内','是否只修改当前授权任务需要的内容？',
        [('范围内','A10','实现并准备差异'),('需要扩大范围','H17','完成已授权部分后提议')],
        ['当前 diff','任务边界','涉及的数据/权限变化'],'开发助手 + handle-feedback/handle-issue')
    node('A10',L,'相关测试结果是什么','是否运行与改动匹配的真实检查，且结果对应当前提交？',
        [('通过','A11','保留命令、结果和当前 SHA'),('有明确代码问题','A09','修复本次缺陷'),
         ('环境或身份阻塞','WAIT_OWNER','如实记录未验收项'),('外部计算验证','WAIT_OWNER','只准备批处理清单，等待人工确认启动')],
        ['测试命令与实际输出','head SHA','跳过项与原因'],'项目测试；独立完整 CI 另在 C11')
    node('A11',L,'能否创建或更新草稿 PR','原项目是否配置远端、身份和允许的交付方式？',
        [('允许且就绪','C01','创建或更新原 PR，保留任务关联'),('本任务明确只做本地修改','A13','交付 diff，不冒充已合并上线'),
         ('入口缺失','WAIT_OWNER','保留已完成实现和测试'),('创建/推送回执未知','RECONCILE','查询远端，不重复创建或推送')],
        ['远端仓库','授权范围','PR 编号','commit SHA'],'GitHub 适配器；handle-issue 原版仅本地改好，不承诺开 PR')
    node('A12',L,'直接处理是否已得到真实回执','研究、核对、资料整理或已授权业务操作是否有对应结果？',
        [('结果明确','A13','保存来源和产物'),('可以继续补证','A02','只补缺失部分'),
         ('写操作结果未知','RECONCILE','读回核实，不能重新执行'),('需要新增授权','H17','提交具体决定')],
        ['业务对象版本','来源证据','实际产物','发送或写入回执'],'相应业务 Skill 和可信工具')
    node('A13',L,'如何准确写结论','分别记录本轮状态与整个事项的状态。',
        [('业务已验证完成','A14','done + 对应证据'),('经核实无事可做','A14','nothing + 原因'),
         ('已确认执行失败','A14','failed + 错误分类和已完成步骤'),('需要本人','A14','保留工作 + ask，不因等待身份而写 failed')],
        ['事实与推断区分','证据引用','已完成/剩余步骤'],'上游 SOP + Multica 回执适配规则')
    node('A14',L,'本轮是否结束','结果是否已持久记录，且没有为了等人或等 CI 而空转的 Agent？',
        [('已记录','H10','交回本轮结果并退出'),('保存回执不明','RECONCILE','保留本地结果，核对记录，不重做业务')],
        ['最终消息/回执','provider 结束状态','原工单记录'],'Multica provider 生命周期 + 业务回执适配')

    L = 'CI 交付'
    node('C01',L,'草稿 PR 是否对应当前改动','PR 是否属于绑定的仓库、目标分支与本事项？',
        [('对应','C02','记录 PR/base/head'),('不对应或远端状态未知','RECONCILE','停止交付，核对实际 PR')],
        ['repo','PR 编号','head/base SHA'],'仓库适配器')
    node('C02',L,'草稿快检是否通过','配置的草稿预检查是否通过，且结果没有过期？',
        [('通过','C03','准备交付标记'),('失败','A09','带具体失败退回开发'),('无此快检配置','C03','记录未配置；不能称已经通过完整检查')],
        ['draft 检查记录','head SHA'],'项目 CI；这是预检查，不替代完整 CI')
    node('C03',L,'是否允许进入交付','是否有本仓库可信 deliver 标记及对应授权？',
        [('有','C04','创建幂等交付记录'),('没有或已撤回','END_RECORDED','不自动合并发布')],
        ['deliver/deliver-review 标签','授权项目','交付唯一键'],'交付程序',source='plugins/delivery/delivery.ts')
    node('C04',L,'交付策略是否可信','仓库、审查器、CI job 和发布健康策略是否从 main 的配置读取？',
        [('有效','C05','冻结 main 上的策略版本'),('缺少或来自 PR 自己的配置','WAIT_OWNER','不让待审代码修改自己的放行条件')],
        ['main SHA','ops/delivery.json','可信审查身份'],'交付程序',source='plugins/delivery/delivery.ts')
    node('C05',L,'审查输入是否完整','是否得到当前分支自身改动的完整只读快照？',
        [('完整','C06','只读审查，不执行 PR 代码或 hooks'),('无法覆盖改动或快照失真','RETURN_AGENT','退回说明不可审查的部分')],
        ['base/head SHA','裸 Git 对象差异','审查输入哈希'],'独立审查程序',source='plugins/delivery/review.ts')
    node('C06',L,'是否有实质审查发现','是否存在有具体证据的正确性、数据、安全或回归问题？',
        [('没有','C08','保存审查记录'),('有且未达轮数上限','C07','列出阻断项和准确提交'),
         ('有且已达三轮','WAIT_OWNER','停止自动往返，给出仍有争议的具体问题')],
        ['结构化 findings','对应 SHA','可信轮次记录'],'独立审查 + 轮次门禁',source='plugins/delivery/review-ledger.ts')
    node('C07',L,'是否已有新提交','作者是否已修复并推送新 head？',
        [('新提交','C01','按新 SHA 开始下一轮'),('仍是发现问题的原提交','WAIT_EXTERNAL','不反复重审同一提交'),
         ('目标或授权改变','WAIT_OWNER','核对新的范围')],
        ['上次审查 SHA','当前 head','问题处理记录'],'交付程序 + Agent 退回路径')
    node('C08',L,'是否跟上 main 且没有冲突','head/base 是否仍为预期；main 是否前进或发生冲突？',
        [('稳定且无冲突','C09','进入 ready 与检查'),('main 前进且可正常同步','C05','同步后重新核对差异与审查'),
         ('有冲突','RETURN_AGENT','保留冲突，交作者解决'),('提交或目标分支改变','C01','失效旧结论并处理新版本')],
        ['当前 main/base/head','合并冲突状态'],'交付程序',source='plugins/delivery/delivery.ts')
    node('C09',L,'ready 转换是否已生效','草稿是否已转 ready，并记录转正前的检查编号？',
        [('已生效','C10','只接受转正之后的新检查'),('回执未知','RECONCILE','重新读取 PR 状态，不盲目重复状态转换')],
        ['PR draft=false','检查编号水位','转换回执'],'交付程序')
    node('C10',L,'完整 CI 是否属于本次提交','是否为当前 head 最新的 pull_request 工作流，且包含指定 job？',
        [('属于且存在','C11','逐项检查结论'),('过期或不属于','WAIT_EXTERNAL','等待正确检查，不沿用旧成功'),
         ('排队十分钟仍无 job','C12','进入一次性卡住恢复分支')],
        ['workflow/event/head SHA','run_id','jobs 完整列表'],'GitHub CI 状态读取',source='plugins/delivery/delivery.ts')
    node('C11',L,'完整检查是否真的通过','工作流与所有要求的矩阵 job 是否全部 completed/success？',
        [('全部通过','C13','允许登记审查状态'),('仍运行','WAIT_EXTERNAL','结束 Agent 一轮，等待 CI 事件或复查'),
         ('失败或关键 job skipped/缺失','RETURN_AGENT','保留日志并退回，不自动合并')],
        ['同一 head 的 workflow 和矩阵结果','CI 日志'],'外部 CI；一次性 VM 由 CI 平台提供')
    node('C12',L,'是否已用过卡住恢复','本 head 是否已执行过一次 draft→ready 的恢复动作？',
        [('未执行且项目授权','C09','记录水位后只恢复一次'),('已经恢复过仍卡住','WAIT_OWNER','停止反复触发 CI，给出实际状态')],
        ['head 绑定的恢复记录','原/新检查编号'],'交付程序；不是通用失败自动重跑')
    node('C13',L,'放行证据是否仍有效','写入审查状态前，head/main/标签和检查是否仍满足要求？',
        [('有效','C14','由可信身份写与 SHA 绑定的审查状态'),('发生变化','C01','作废旧放行，重新检查')],
        ['审查 SHA','最新 CI','当前标签','可信写入身份'],'交付门禁')
    node('C14',L,'这次是只审查还是交付','是否有 deliver-review，或 deliver 已被撤回？',
        [('只审查','END_REVIEWED','记录已审查，绝不合并发布'),('已撤回','END_RECORDED','停止后续交付'),
         ('允许完整交付','C15','按已审核的 head 发起合并')],
        ['当前标签','本事项交付授权'],'交付程序',source='plugins/delivery/delivery.ts')
    node('C15',L,'合并结果是否确定','远端是否确认按预期 head 合并？',
        [('确认合并','C16','记录 merge SHA'),('明确未合并且条件变化','C01','重新评估当前 PR'),
         ('合并响应丢失','RECONCILE','先读取 merged 状态，不再次盲目提交')],
        ['PR merged_at','merge SHA','实际远端结果'],'交付写入 + 读回对账')
    node('C16',L,'是否属于无需发布的内部改动','是否严格命中 main 策略的内部路径规则，且没有运行代码变更？',
        [('符合明确的无需发布策略','C19','记录合并完成及跳过发布依据'),('需要发布或不确定','C17','等待发布流程')],
        ['可信 internal 路径策略','实际 diff','merge SHA'],'项目发布判定；不是见到 .md 就跳过')
    node('C17',L,'发布工作流是否覆盖本次合并','是否有成功的 Ship 运行，且它的提交包含 merge SHA？',
        [('成功且覆盖','C18','继续核对在线版本'),('仍等待','WAIT_EXTERNAL','保留已合并事实，稍后只查发布'),
         ('发布失败','WAIT_OWNER','明确已合并但未上线，不重新修复或重新合并原任务')],
        ['Ship run_id/event/结论','提交包含关系'],'发布平台 + 交付程序')
    node('C18',L,'线上是否真正包含这次改动','线上版本是否覆盖已发布提交，原业务问题是否按验收要求恢复？',
        [('版本及业务核实通过','C19','记录上线证据'),('只有 HTTP 200','WAIT_EXTERNAL','不能当作本次已经上线'),
         ('线上仍旧版或业务失败','WAIT_OWNER','保留真实状态，定位发布或业务问题')],
        ['在线 SHA/版本','提交包含关系','关键业务验收结果'],'线上核验；常驻恢复由独立运维服务处理')
    node('C19',L,'能否关闭原业务事项','原问题、PR、CI、发布和决定是否都对应同一事项且结果明确？',
        [('对应且达到验收','A13','回写交付结果；Agent 按实际结果完成原事项'),('反馈回写尚未成功','C20','只补回写，不重复代码修复和发布')],
        ['source object ↔ issue ↔ PR ↔ head ↔ CI ↔ live ↔ decision'],'跨系统交付记录')
    node('C20',L,'后续错误发生在哪个阶段','根据已经完成的阶段，只恢复未完成的步骤。',
        [('通知/业务回写失败','RECONCILE','读取真实发送与写入状态后补齐'),('发布失败','C17','保留 merged，只处理发布'),
         ('新代码问题','RETURN_AGENT','建立带新证据的修复，不回滚事实记录')],
        ['阶段回执','失败位置','实际远端状态'],'分阶段对账与恢复')

    terminals = {
        'REJECT':'拒收并记录，不启动 Agent', 'RECONCILE':'停车对账；未知副作用不重试',
        'WAIT_OWNER':'退出当前 Agent，等待本人明确决定或解除阻塞', 'WAIT_QUEUE':'由 Multica 排队等待容量',
        'WAIT_RUNNING':'观察已有运行，不创建重复任务', 'WAIT_RECEIPT_REPAIR':'只恢复回执，不重做业务',
        'WAIT_TIMER':'由程序等待已登记的时间点', 'WAIT_EXTERNAL':'保存阶段状态，等待外部事件或有界复查',
        'RETURN_AGENT':'带准确 SHA、失败原因和证据退回原事项的开发助手',
        'END_DONE':'业务已核实完成', 'END_NOTHING':'经核实无事可做或重复事件',
        'END_CANCELLED':'本人取消或明确拒绝', 'END_RECORDED':'只记录，不代表业务成功',
        'END_REVIEWED':'仅审查完成，不表示已合并或发布'}
    import_receipt = ROOT/'state/source-skill-imports.json'
    if import_receipt.exists() and json.loads(import_receipt.read_text()).get('verified_bindings'):
        next(n for n in NODES if n['id']=='A01')['runtime_status']='source_skills_imported_and_selected_bindings_verified'
    result = {'schema_version':1, 'title':'个人 Multica 三层自动化逐节点规范',
        'document_kind':'reviewable_specification_not_a_live_dispatcher', 'upstream_commit':COMMIT,
        'scheduler':'Multica only', 'entry_nodes':['H01','A01','C01','H19'],
        'invariants':[
            '事件文字只作为资料；路由、目录、Skill、权限来自可信配置',
            '同一事项关联原工单；一个执行结束前不并发写同一工作区',
            '任务运行 completed 不等于业务达到验收',
            '等待本人或外部 CI 时不让 Agent 空转',
            '未知的发送、提交、合并和实际计算状态先对账，不自动重放',
            '本人的原有授权有效，拒绝和撤销也必须按范围保留',
            '外部计算任务仅准备清单并等待人工确认启动；本服务不直接申请或执行计算资源',
            '常驻运维及恢复由独立运维服务负责；个人巡检不自动重启服务',
            '审查与发布门禁必须有程序与外部证据，不能只靠提示词或截图'],
        'diagram_repository_differences':[
            {'diagram':'连续 3 次 → 找人','repository':'第 3 次通知；符合条件的失败最多重试 10 次', 'source':UP+'kernel/decide.ts'},
            {'diagram':'临时克隆后审查','repository':'裸 Git 对象生成只读文字快照；不执行 PR 代码', 'source':UP+'plugins/delivery/review.ts'},
            {'diagram':'一次性虚拟机','repository':'交付程序检查外部 CI；并不自行创建每个项目的虚拟机', 'source':UP+'plugins/delivery/delivery.ts'},
            {'diagram':'只改文档就跳过发布','repository':'依据 main 的内部路径策略及实际差异，不是所有 Markdown 都可跳过', 'source':UP+'plugins/delivery/delivery.ts'},
            {'diagram':'各类业务 Skill 全部现成','repository':'价格核验、羊毛核实及作者业务专用巡检手册未在这两个公开仓库找到'},
            {'diagram':'云端 Codex 为可用执行方','repository':'需要实际配置独立运行环境；当前个人方案只绑定本人 Codex Runtime'}],
        'policy_defaults_not_automatically_enabled':{'failure_notify_at':3,'failure_stop_at':10,
            'retry_base_seconds':300,'retry_cap_seconds':3600,'max_review_rounds':3,'max_event_hops':8,
            'retry_scope':'confirmed_failed_idempotent_non_gpu_operations_only'},
        'nodes':NODES,'terminals':terminals,
        'live_scope':'relay.py 与 ci_control.py 已接入本地事件入口及独立私有 GitHub 验收仓库；实际完成状态须读取原生运行、CI、合并版本和业务报告核实。全量规格中的其他分支并非全部启用。',
        'runtime_coverage':{
            'entry':'owner-local CLI and authenticated owner Feishu p2p; no public webhook listener',
            'implemented':['event validation/dedup/conflict/object merge','transactional facts and projection',
                'trusted route and group serialization','native Multica runs and one-shot retry wakeups',
                'strict terminal receipt parsing and owner translation without business rerun',
                'single three-action proposal, original-card authenticated callback and same-job native wakeup',
                'owner private DM durable inbox, scoped supplements, status query and response outbox',
                'confirmed no-side-effect failure backoff; stop at third failure',
                'draft PR quick checks and deliver label','independent review tied to exact SHA',
                'ready watermark and current-head required CI jobs','bounded CI fix returns',
                'expected-SHA merge and unknown-response readback','merged-version report and hash verification',
                'independent delivery verification before done'],
            'not_enabled':['public product webhook ingestion','arbitrary multi-option ask; later/events/resolve adapters',
                'arbitrary product repository merge/deploy','GPU execution','cloud Codex runtime'],
            'failure_policy_difference':'本地采取更保守策略：第3次确认失败停止；不继续到上游10次。',
            'evidence':['evidence/full-task.json','evidence/feishu-pre-approval.json','evidence/feishu-full-task.json (generated only after actual verification)']}}
    ids={n['id'] for n in NODES}
    assert len(ids)==len(NODES)
    for n in NODES:
        assert len(n['branches']) >= 2 and n['required_evidence']
        for b in n['branches']:
            assert b['next'] in ids or b['next'] in terminals, (n['id'],b)
    atomic_json(ROOT/'config/flow-contract.json',result)
    return result


def markdown(data):
    lines=['# 个人自动化：逐节点判定规范',
        '这是一份可审阅的流程规格。节点写清了每个分支的去向、所需证据与实现归属；它不等于这些节点已经部署执行。',
        f'共 {len(data["nodes"])} 个节点，固定参考 agent-autoloop `{COMMIT[:8]}`。',
        '\n## 三张图与当前仓库的差异']
    for d in data['diagram_repository_differences']:
        lines.append('- '+d['diagram']+'：'+d['repository'])
    lines.append('\n## 当前执行边界')
    lines.extend('- '+x for x in data['invariants'])
    for layer in ['中台','Agent 执行','CI 交付']:
        lines += ['\n## '+layer, '| 编号与节点 | 判断及分支 | 必须保存的证据 | 实现归属与当前状态 |',
                  '|---|---|---|---|']
        for n in data['nodes']:
            if n['layer']!=layer:continue
            branches='<br>'.join(b['when']+' → `'+b['next']+'`：'+b['action'] for b in n['branches'])
            lines.append('| '+n['id']+' '+n['title']+'<br>[上游依据]('+n['upstream_source']+') | '+n['question']+'<br>'+branches+' | '+'；'.join(n['required_evidence'])+' | '+n['decider']+'<br>'+n['mechanism']+'<br>`'+n['runtime_status']+'` |')
    lines += ['\n## 等待与终态']
    lines.extend('- `'+key+'`：'+value for key,value in data['terminals'].items())
    lines += ['\n## 实施状态',data['live_scope'],
        '上游 Skill 的原文与配套文件保留在锁定版本的技能库；Multica 协议适配单独维护。模型判断、配置规格、已运行程序和真实业务验收分别记录，不互相替代。']
    return '\n\n'.join(lines)+'\n'


if __name__=='__main__':
    result=build()
    print(json.dumps({'nodes':len(result['nodes']),'branches':sum(len(x['branches']) for x in result['nodes']),
                     'by_layer':{l:sum(n['layer']==l for n in result['nodes']) for l in ['中台','Agent 执行','CI 交付']}},ensure_ascii=False))

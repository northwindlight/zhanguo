"""Eight-nation hooks: privileged Zhou tributaries and terminal objectives."""
from engine.scenario_mod import ScenarioMod

ZHOU="周"
IDS={ZHOU:"scenario:zhou"}
# Executable scenario constants: one source for the hook and the victory check.
BLOC_ID='scenario:zhou-tianxia'
BLOC_NAME='周天下'
TRIBUTE_PERCENT=10
FOUND_FEE=100
ZHOU_VOTE_WEIGHT=3
MIN_MEMBERS=5

CHARTER = (
    "【本剧本之志：六王毕，四海一】\n"
    "天下定于一 —— 八国并立只是暂局，本剧本要求**一统天下**；这一句**覆盖**前面那句"
    "「这局没有预设目标」。这不是看海种田局：苟安者终被吞并，富国而不扩土等于替别人攒家当。\n"
    "★ **争胜与保全是不同结局**：\n"
    "  · **尊王路线（周争胜、诸侯自保）**：周任盟主、联盟名为「周天下」，周及其周天下附庸覆盖全部存续国家且总成员至少5国（含周），"
    "在完整回合结算后触发终局：**仅周获胜，其他成员为「臣属保全」：未胜未败，不是共同胜利或次要胜利**。"
    "这是接受周的天下秩序和朝贡义务、保全国号与国祚的自保结局，不代表本国取得天下主导权。"
    "仅接受邀请或提前入盟不保证终局保全；条件未齐仍须博弈，仍可能亡国，退出者不保留尚未实现的保全资格。\n"
    "★ **周天下附庸不是免贡盟友**：周为盟主时，其他盟友自动成为周天下附庸，保留正常盟友全部权力，"
    "但每期必须向周上交实际生产的10%（金币及各类物资按每期全国同类总产出计贡，小数按附庸、宗主及资源跨期累计，满1向下取整扣取，余数结转；逐项先扣，电力除外，收到的贡品不再抽成）。"
    "向周称臣会自动创建或加入「周天下」，适用10%和盟友权力。其他宗主的普通附庸上交15%，"
    "完全丧失外交权，随宗主参战，无表决权；仅宗主可和平释放，附庸只能通过独立战争脱离。"
    "普通附庸不计入周天下胜利覆盖。加入是持续让渡生产收益，不能只比较一次外交手续费。\n"
    "★ **原附庸移交**：任何宗主加入周天下时，其全部原附庸一并移交周，直接成为周天下附庸，"
    "各自向周交10%、享有正常盟友权力；不保留诸侯兼任宗主的双层结构。周天下成员随后取得的附庸也直接归周。"
    "普通宗主灭国或向其他普通宗主称臣时，其原附庸则在回合末释放，不形成双层附庸；周天下的移交是本剧本例外。例如秦原有楚为普通附庸，秦加入周天下后，秦与楚均直接臣属于周，秦失去楚的贡赋与外交控制。\n"
    "★ **王室不可称臣**：周不能成为任何国家的附庸，称臣和平条款也不能适用于周；周只能保持非附庸地位或灭国。"
    "周任周天下盟主时不能移交盟主权力。周若灭国，周天下按普通联盟规则继任盟主，保留剩余盟友关系，"
    "但朝贡和原附庸自动移交机制全部失效，剩余成员为普通盟友，不再有周天下胜利。\n"
    "★ **王室票权**：周在周天下联盟表决中一票计三票（赞成、反对、弃权均按三票计；周未投票自动反对也按三票反对计）。"
    "周灭国或周天下脱离周的领导后不再有票权。\n"
    "★ **称臣与建盟结算**：可用 submit_vassalage(target=周的国家键) 主动向周称臣；行动期只提交，"
    "回合末外交结算时，若周尚未建盟，直接扣周100金、自动创建「周天下」并由周任盟主，无须周再接受；"
    "周资金不足则本次称臣失败，不透支。已有周天下时不再收这100金，申请称臣仍由现有成员表决，"
    "以保留盟友的入盟表决权。周主动邀请正常创盟也按建盟费100金，仅收一次。"
    "称臣、关系转换和扣费均在所有国家行动结束后结算；外交中的宣战最后处理。"
    "全覆盖时当回合结算即判胜，不另加上贡等待期。\n"
    "  · **终极胜利 —— 兼并天下**：把另外七家全灭，自己当那个唯一的主人。\n"
    "★ **结盟的权责**：联盟是完整外交实体；保障、共同防御、宣战、议和须联盟表决，"
    "成员不能个人决定。入盟时原个人保障/共同防御作废，退盟不恢复；盟内互不攻击、共享视野、互通领土，"
    "各国仍自行经营、指挥军队。任一成员交战就锁住全盟退盟与解散；盟主须先转让才能退出。"
    "退盟后向周或任何原盟国宣战，仍与对方整个联盟交战。选择尊王是臣属自保，只有周取得胜利；"
    "若追求独占天下，应权衡结盟后失去的外交自主权和未来的对手规模。\n"
    "★ **周王室的志向**（各家都该知道）：**复振王纲** —— 它不靠杀，靠**诸侯来朝**，会四处"
    "拉人入「周天下」。别以为它只会尊王：**周也一样能走「兼并天下」那条终极胜利的路**，"
    "也一样能**先动手打别国**。开局的七条条约方向统一为：**秦、魏、韩、赵、燕、齐、楚各自保障周**。"
    "**保障人＝七雄各国，受保护国＝周；周没有反向保障七雄。**"
    "第三方宣战周时，仍负有效义务且未受休战阻挡的保障国才会加入周的防守方。"
    "例如**赵宣战燕，不会因这七条初始保障召来周**；其他新订条约、联盟或附庸关系另看当前外交面板。"
    "保障是单向的，只有共同防御才是双向防守义务。\n"
    "★★★ **大字 · 反击无罪**（每家都给我记住）：那七张纸**只在「宣战」那一刻响一次** —— "
    "**宣战**周 ⇒ 当时仍有有效保障义务且未被休战阻挡的国家自动防守参战；义务只传导一跳，不递归。"
    "已经在和周打的人，再 atk 夺它的地、砸它的军、一路推进、直捣王城，"
    "**一个外国都不会因此参战**：引擎里**没有**「谁动周谁挨打」这种隐藏机制，一个字都没有。"
    "反向也不成立——周主动宣战别国时，这七条保障不替周召来进攻援军。"
    "新的合法宣战仍可能增援既有战线；攻击本身不再次拉人，军事支出仍照常。\n"
    "★ 但那七张纸**会烧**：保障**只要不在战时，随时可以撤回**（`cancel_guarantee`，付外交费；"
    "战时条约冻结，撤不了）；周**实际入盟或创盟成立**时，原个人保障全部作废，"
    "仅发出创盟邀请不会烧掉保障。旧保障失效后，联盟本身仍提供全盟防守；不能据此把盟主当成落单国家。"
)


def check_victory(world, trigger_victory):
    """Scenario program: inspect world and submit any declared victory event."""
    call=lambda cap,method,*args,**kwargs:world.runtime.object_call(world,cap,method,*args,**kwargs)
    living=set(call('native:nation-inspection','ids'))
    if not living:return
    period=call('native:government','period')-1  # Just-completed cycle, after all domains settle.
    event=None
    if len(living)==1 and len(call('native:nation-inspection','snapshot'))>1:
        winner=next(iter(living))
        name=call('native:nation-inspection','get',winner).name
        event={'type':'eight_nations.conquest','period':period,'winners':[winner],
               'secondary_winners':[], 'message':f'兼并天下：{name}成为唯一存续国家，获得终极胜利。'}
    else:
        zhou=IDS[ZHOU]
        bloc=call('native:diplomacy','alliance',zhou) if zhou in living else None
        subjects={s.subject for s in call('native:diplomacy','snapshot',zhou).vassals
                  if s.overlord==zhou and s.kind=='tributary'} if zhou in living else set()
        if (bloc and bloc.chief==zhou and bloc.name==BLOC_NAME and len(subjects)+1>=MIN_MEMBERS
            and subjects|{zhou}==living and set(bloc.members)==living):
            others=sorted(living-{zhou})
            names='、'.join(call('native:nation-inspection','get',n).name for n in others)
            event={'type':'eight_nations.zhou_tianxia','period':period,'winners':[zhou],
                   'secondary_winners':[],'preserved':others,'alliance':bloc.id,
                   'message':f'周及周天下附庸覆盖全部{len(living)}个存续国家（含周），周为盟主、附庸强制上贡10%：'
                             f'周获胜；{names}臣属保全（未胜未败，保全国号与国祚，不列入胜者或次要胜者）。'}
    if event:
        trigger_victory(event)
        call('native:intelligence','emit','victory',event['message'],public=True,details=event)



class EightNationsMod(ScenarioMod):
    text=CHARTER

    def on_start(self,world):
        self.runtime.object_call(world,'native:diplomacy','configure_subject_alliance',
                                 IDS[ZHOU],BLOC_ID,BLOC_NAME,TRIBUTE_PERCENT,FOUND_FEE,True,True,True,
                                 overlord_vote_weight=ZHOU_VOTE_WEIGHT)

    def on_new_game(self,world):
        # 开局关系属于剧本，不要求 CLI 操作者另选某个 Python 建档器。
        # 只在全部初始国家登场后执行；绑定、续档和行政登场均不能重建已撤条约。
        call=lambda cap,method,*args:self.runtime.object_call(world,cap,method,*args)
        actors=call('native:nation-inspection','ids')
        zhou=IDS[ZHOU]
        if zhou not in actors:return
        for actor in actors:
            if actor!=zhou:call('native:diplomacy','seed_pact','guarantee',actor,zhou)

    def on_settlement(self,world,trigger_victory):
        check_victory(world,trigger_victory)

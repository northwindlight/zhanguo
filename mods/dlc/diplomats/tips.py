"""Reading and persuasion advice included in every diplomat turn briefing."""

from presentation.tips import random_tip

TIPS = (
    '出门前读一本，入席前重读一段。温故而知新，旧书也能照出今天的新局面。',
    '先挑今天用得上的书。游历见过的事，拿回馆藏里找前人的看法。',
    '读到一段好论说，试着拿它去解释眼前一个国家的困局。',
    '重读时换一个问题。同一本书可以先教你择主，下回再教你拆盟。',
    '赶路途中无法回信。启程前把合纵的时机和条件告诉各方。',
    '手握两本书，试着找它们一个相反的判断，再问眼下哪边成立。',
    '首辅通常不能改变国策。若要改变列国的敌友关系，趁战事未起，直接请见君主。',
    '见君主先答能不能打、要不要留兵、该不该举债。再说哪条条件能让你改判。',
    '每等一回合都要付代价。说清等来的好处值不值得眼前错过的战机或盟约。',
    '一个朝廷每回合都在重新请示同一件事，当面指出它究竟因此失去了什么。',
    '认出一个国家的病根。没有能用的钱、没有肯到场的盟友、无人肯定夺，治法各异。',
    '打不了又缺钱，问常备军究竟替国家守住了什么。能裁便提出裁军的国策。',
    '大国最该问诸邻何时合纵。趁各国尚未同心，指出哪一胜能改列国站队。',
    '弱国合纵要有人肯第一时间兑现。写清谁出力、何时到、拖延要付什么代价。',
    '要小国变法，就点名哪条旧国策必须停。改完能争什么，也要当面说出。',
    '对方只问几金利钱时，告诉他借款与错失市政厅各要付多大代价。',
    '见首辅说清战略目的和期限。军队怎么编、建设怎么排，请他拿方案。',
    '引一句古人，落到眼前一件决定。夸张的比喻可以说透风险，关键事实要守得住。',
    '给朝廷寄信前先想清楚，你要收信人在下回合办哪一件事。',
    '隔几个回合复盘一次，追问哪场仗、哪份盟约、哪道经济国策因你而改。',
    '手有余钱时也可以把资本投到列国：先向首辅取得特许经营，用产业、税收和产出替你说话；首辅也需要招商引资。',
)

TIPS_EN = (
    'Read before you set out, and reread a passage before your audience. An old book can illuminate a new situation.',
    'Choose something you can use today. Look for earlier accounts of what you have seen on your travels.',
    'When you find a good argument, try using it to explain the present difficulties of one state.',
    'Bring a new question when you reread. A book that taught you to choose a patron can teach you to break an alliance next time.',
    'You cannot reply while travelling. Send your coalition terms and timing before you leave.',
    'Find a judgment on which two books disagree, then ask which applies to the present situation.',
    'Ministers usually cannot change policy. To change who sides with whom, seek the ruler before war breaks out.',
    'Tell the ruler whether to fight, keep a garrison, or borrow. Then name the condition that would change your mind.',
    'Waiting costs a turn. Say whether what you gain by waiting is worth the battle or treaty you forgo.',
    'When the court keeps asking for approval on the same matter, say plainly what the delay has already cost.',
    'Diagnose the weakness. Unusable funds, absent allies, and indecision call for different remedies.',
    'When a poor state cannot fight, ask what its standing army protects. Recommend cuts where it can afford them.',
    'Ask when the neighbours could unite. While they disagree, name the victory that could change their allegiances.',
    'A weak state needs partners who act on time. Name who will help, when, and what delay will cost.',
    'Name the old policy a small state must abandon to reform, and what the change will let it achieve.',
    'When the court fixates on interest, compare the burden of the loan with the cost of missing the town hall.',
    'Give the first minister the strategic objective and deadline. Let the minister organise the army and construction.',
    'Cite an old authority for a decision here and now. A vivid analogy can expose the stakes while the facts stay sound.',
    'Before writing to a court, decide what you want the recipient to do next turn.',
    'Review your work after a few turns. Which battle, treaty, or economic policy changed because of you?',
    'With spare gold, you can invest in a host: win a franchise from the first minister, then let your taxes and output speak for you.',
)


def diplomat_tip(key, language):
    english = str(language or '').split('-')[0].lower() == 'en'
    return random_tip(key, tips=TIPS_EN if english else TIPS)

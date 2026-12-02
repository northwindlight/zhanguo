"""Dedicated query prose over the latest detached player observation."""
from .facts import flatten
from .views import player_atlas


class QueryPresentation:
    def observation(self,actor,**facts):
        return {'actor':actor,'period':self._period,'facts':{**self._facts.get(actor,{}),**facts}}

    def building_names(self,rows):
        groups={}
        for row in rows:groups.setdefault(row['kind'],[]).append(row)
        parts=[]
        for kind,items in groups.items():
            name=self.label('content',kind)
            if kind=='native:castle' or any(row.get('level',1)>1 for row in items):
                name+=' L'+str(max(row.get('level',1) for row in items))
            else:name+='×'+str(len(items))
            parts.append(name)
        return '、'.join(parts) or self.text('query.none')

    def query_body(self,action,args,data,actor):
        layer=getattr(self,'tool_layer',None)
        if layer is not None:
            rendered=layer.panel(action,data,args,actor,self)
            if rendered is not None:return rendered
        if (action=='player_state' and layer is not None and isinstance(data,dict)
                and {'facts','actor','period','can_act'}<=data.keys()
                and isinstance(data['facts'],dict) and {'econ','government','foreign'}<=data['facts'].keys()):
            from .briefing import sections
            facts = flatten(data['facts'])
            preview = (facts.get('econ') or {}).get('preview') or {}
            cues = {'capital_warning':(facts.get('frontier') or {}).get('capital_warning'),
                     'energy_capacity':preview.get('energy'),
                     'stock_shortfalls_before_production':preview.get('production_shortfalls'),
                     'production_tribute':preview.get('tribute'),
                     'production_tribute_receivables':preview.get('tribute_receivables')}
            status = self.text('query.acting' if data['can_act'] else 'query.ended')
            head = self.text('brief.head',period=data['period'],status=status)
            names, current_actor = self._names, self._actor
            try:
                body = sections(self,data,[],cues,lambda ident:self.label('content',ident),strategic=True)
            finally:
                self._names, self._actor = names, current_actor
            return '\n\n'.join([head, *(text for _,text in body), self.text('brief.strategic_queries')])
        if action=='view' and isinstance(data,list):
            return player_atlas(self.observation(actor,view=data),self.text)
        return None

    def army_list(self,rows,actor):
        # 本国军、他国军、静态野人分开；海量野人不应挤掉本国行动状态。
        own=sorted((u for u in rows if u['owner']==actor),key=lambda u:u['id'])
        foreign=sorted((u for u in rows if u['owner'] not in (actor,'野人')),key=lambda u:(u['owner'],u['id']))
        guards=[u for u in rows if u['owner']=='野人']
        period=self._period
        ready=sum(1 for u in own if u.get('born_turn')!=period and not u.get('engaged') and u.get('moved_turn')!=period)
        lines=[self.text('query.army_head',own=len(own),ready=ready,foreign=len(foreign),guards=len(guards))]
        lines.extend(self.army_line(u) for u in own)
        lines.extend(self.army_line(u) for u in foreign)
        if guards:
            places='、'.join(self.pos([u['x'],u['y']],actor=actor) for u in guards[:12])
            if len(guards)>12:places+=f'…另{len(guards)-12}处'
            lines.append(self.text('query.guard_hint',count=len(guards),places=places))
        return '\n'.join(lines)

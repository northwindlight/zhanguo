using Godot;
using System;
using System.Collections.Generic;
using System.Text.Json.Nodes;

public partial class MainMenu
{
    private const string DiplomatsDlc="diplomats";
    private sealed class DiplomatDraft
    {
        public string Name="";
        public ApiProfile? Profile;
        public int Gold=200;
    }

    private readonly List<DiplomatDraft> _diplomats=new();
    private readonly List<(VBoxContainer Box,VBoxContainer Rows)> _diplomatEditors=new();
    private bool DiplomatsEnabled=>EditionDlc.ContainsKey(DiplomatsDlc)&&_dlcSelection.Contains(DiplomatsDlc);

    private void BuildDiplomatEditor(VBoxContainer parent)
    {
        var box=new VBoxContainer();
        parent.AddChild(box);
        var rows=new VBoxContainer();
        box.AddChild(rows);
        var add=new Button { Name="AddDiplomat",Text="+ 添加纵横家" };
        box.AddChild(add);
        _diplomatEditors.Add((box,rows));
        add.Pressed+=()=>{
            _diplomats.Add(new DiplomatDraft { Profile=_profiles.Count>0?_profiles[0]:null });
            RefreshDiplomatEditors();
        };
    }

    private void RefreshDiplomatEditors()
    {
        foreach(var (box,rows) in _diplomatEditors)
        {
            box.Visible=DiplomatsEnabled;
            if(!box.Visible)continue;
            foreach(var child in rows.GetChildren())
            {
                rows.RemoveChild(child);
                child.QueueFree();
            }
            for(int index=0;index<_diplomats.Count;index++)
                rows.AddChild(DiplomatRow(_diplomats[index],index));
        }
    }

    private HBoxContainer DiplomatRow(DiplomatDraft draft,int index)
    {
        var row=new HBoxContainer();
        var name=new LineEdit { Name="DiplomatName"+index,Text=draft.Name,PlaceholderText="纵横家姓名",MaxLength=40,SizeFlagsHorizontal=SizeFlags.ExpandFill };
        name.TextChanged+=value=>draft.Name=value;
        row.AddChild(name);
        var profile=new OptionButton { Name="DiplomatProfile"+index,ClipText=true,SizeFlagsHorizontal=SizeFlags.ExpandFill };
        if(_profiles.Count==0)
        {
            profile.AddItem("请先添加模型档案");
            profile.Disabled=true;
        }
        else
        {
            foreach(var saved in _profiles)profile.AddItem(saved.Name);
            int selection=draft.Profile==null?-1:_profiles.IndexOf(draft.Profile);
            profile.Select(Math.Max(0,selection));
            draft.Profile=_profiles[profile.Selected];
            profile.ItemSelected+=value=>draft.Profile=_profiles[(int)value];
        }
        row.AddChild(profile);
        var gold=new SpinBox {
            Name="DiplomatGold"+index,MinValue=0,MaxValue=1000000,Step=1,Value=draft.Gold,Suffix="金",
            TooltipText="个人初始资金",CustomMinimumSize=new Vector2(112,0),UpdateOnTextChanged=true,SelectAllOnFocus=true,
        };
        gold.ValueChanged+=value=>draft.Gold=(int)value;
        row.AddChild(gold);
        var remove=new Button { Name="RemoveDiplomat"+index,Text="移除" };
        remove.Pressed+=()=>{_diplomats.Remove(draft);RefreshDiplomatEditors();};
        row.AddChild(remove);
        return row;
    }

    private bool ApplyDiplomats(JsonObject config,ref string error)
    {
        if(!DiplomatsEnabled||_diplomats.Count==0)return true;
        if(config.ContainsKey("diplomats"))
        {
            error="请在 DLC 表单或附加 JSON 中选择一种方式配置纵横家。";
            return false;
        }
        var rows=new JsonArray();
        foreach(var draft in _diplomats)
        {
            var profile=draft.Profile;
            if(string.IsNullOrWhiteSpace(draft.Name)||profile==null||!_profiles.Contains(profile))
            {
                error="请为每名纵横家填写姓名并选择模型档案。";
                return false;
            }
            var actor=new JsonObject {
                ["provider"]=profile.Provider,["base_url"]=profile.BaseUrl,["api_key"]=profile.ApiKey,["model"]=profile.Model,
            };
            ParseObject(profile.ExtraJson,"纵横家模型档案",ref error,actor);
            if(error!="")return false;
            actor["name"]=draft.Name.Trim();actor["start_gold"]=draft.Gold;
            actor.Remove("opencode_session");
            SetGoSession(actor);
            rows.Add(actor);
        }
        config["diplomats"]=rows;
        return true;
    }
}

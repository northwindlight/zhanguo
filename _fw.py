import json, time
import torch
torch.set_num_threads(1)
from rl.economy.model import load_policy
model,saved=load_policy('round13.pt')
model.eval()
out={}
with torch.inference_mode():
    for n in (200,400,800,1200,2000):
        ctx=torch.randn(1,12,96); cand=torch.randn(1,n,96)
        cand[:,:,5:10]=0; cand[:,:,6]=1
        batch=dict(context=ctx,candidates=cand,context_mask=torch.ones(1,12,dtype=torch.bool),
                   candidate_mask=torch.ones(1,n,dtype=torch.bool),legal=torch.ones(1,n,dtype=torch.bool),
                   limits=torch.ones(1,n))
        for _ in range(3): model(batch)
        t=time.process_time(); reps=20
        for _ in range(reps): model(batch)
        dt=(time.process_time()-t)/reps
        out[n]=dict(ms=round(dt*1000,3), per_s=round(1/dt,1))
print(json.dumps(out,indent=1))
print('params',sum(p.numel() for p in model.parameters()))

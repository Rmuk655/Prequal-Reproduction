# Pool-fallback counts per 5 s for Prequal client logs. Usage: plot_pool_fallback.py TITLE GLOB_UNDER_RESULTS OUT.png RESULTS_DIR
import csv,glob,sys,numpy as np
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt
R=sys.argv[4]  # results dir, e.g. results/reproduction-100x100-s301-303-20261113-1753
fig_name,pattern,seeds=sys.argv[1],sys.argv[2],[301,302,303]
dirs=sorted(glob.glob(f"{R}/{pattern}"))
out=sys.argv[3]
BIN=5.0
fig,ax=plt.subplots(1,2,figsize=(12,4.2))
for d,seed in zip(dirs,seeds):
    t=[];f=[]
    for fn in glob.glob(d+"/client-*.csv"):
        for x in csv.DictReader(open(fn)):
            if x["policy"]!="prequal": continue
            t.append(float(x["scheduled_us"])/1e6); f.append(x["pool_fallback"] not in("0","","false","False"))
    t=np.array(t);f=np.array(f)
    b=(t//BIN).astype(int); n=b.max()+1
    tot=np.bincount(b,minlength=n); fb=np.bincount(b,weights=f,minlength=n)
    xs=np.arange(n)*BIN
    ax[0].plot(xs,fb,label=f"seed {seed}")
    ax[1].plot(xs,100*fb/np.maximum(tot,1),label=f"seed {seed}")
    print(fig_name,seed,"queries",len(t),"fallbacks",int(f.sum()),"first fallback bin counts",fb[:3],"last fallback at",xs[np.nonzero(fb)[0].max()] if f.any() else None)
ax[0].set(title=f"{fig_name}: pool fallbacks per {BIN:.0f} s (Prequal, N=100)",xlabel="Wall seconds since run start",ylabel="Fallback selections")
ax[1].set(title="Share of selections using fallback",xlabel="Wall seconds since run start",ylabel="% of selections")
for a in ax: a.legend(); a.grid(alpha=.3)
ax[0].set_yscale("symlog")
fig.tight_layout(); fig.savefig(out,dpi=110)

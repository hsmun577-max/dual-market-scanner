"""Train a dated Korean daily-bar model; input JSONL [symbol, [[date,*ohlcv],...]]."""
import argparse
import json
from pathlib import Path
import numpy as np

from early_surge_model import FEATURES,HORIZON,VERSION,features,label

FIT_END = "20260622"
CAL_START = "20260701"
CAL_END = "20260824"
TEST_START = "20260901"
AVAILABLE = "2026-12-09"


def samples(data):
    for code, rows in data.items():
        if not code.endswith((".KS",".KQ")) or len(rows)<120:
            continue
        idx = {r[0]:r[4] for r in data["KOSPI" if code.endswith(".KS") else "KOSDAQ"]}
        for i in range(20,len(rows)-HORIZON):
            date = rows[i][0]
            if date < "20250101":
                continue
            # Fixed embargo close to boundaries prevents overlapped 3-session labels.
            split = ("fit" if date<=FIT_END else "cal" if CAL_START<=date<=CAL_END else
                     "test" if date>=TEST_START else None)
            if split is None or not all(r[0] in idx for r in rows[i-5:i+1]):
                continue
            if split == "fit" and rows[i+HORIZON][0]>=CAL_START or split == "cal" and rows[i+HORIZON][0]>=TEST_START:
                continue
            vector = features([r[1:] for r in rows[i-20:i+1]],[idx[r[0]] for r in rows[i-5:i+1]])
            if vector is None:
                continue
            y = label([r[1:] for r in rows[i+1:i+HORIZON+1]])
            if y is not None:
                yield split,vector,y


def rate(y):
    return dict(n=len(y),hits=int(y.sum()),rate=round(float(y.mean()),6) if len(y) else None)


def train(data):
    groups = {key:[] for key in ("fit","cal","test")}
    for split,x,y in samples(data):
        groups[split].append((x,y))
    X,y = (np.array(a,dtype=float) for a in zip(*groups["fit"]))
    mean, scale = X.mean(0), X.std(0)
    scale = np.where(scale>1e-9,scale,1)
    def design(X):
        z=np.clip((X-mean)/scale,-5,5)
        return np.c_[np.ones(len(z)),z]
    Z=design(X)
    w=np.zeros(Z.shape[1])
    for _ in range(600):
        p=1/(1+np.exp(-Z@w))
        penalty=np.r_[0,.02*w[1:]]
        w-=.25*((Z.T@(p-y))/len(y)+penalty)
    Xc,yc=(np.array(a,dtype=float) for a in zip(*groups["cal"]))
    Xt,yt=(np.array(a,dtype=float) for a in zip(*groups["test"]))
    cut=float(np.quantile(design(Xc)@w,.90))
    return dict(version=VERSION,features=FEATURES,available_from=AVAILABLE,mean=mean.tolist(),scale=scale.tolist(),
                coef=w[1:].tolist(),intercept=float(w[0]),validation_cut=cut,validation={
                    "fit":rate(y),"cal":rate(yc),"test":rate(yt),"test_high":rate(yt[(design(Xt)@w)>=cut]),
                    "test_start":TEST_START,"test_end":max(r[-1][0] for r in data.values() if r),
                    "universe":sum(len(r)>=120 for k,r in data.items() if k.endswith((".KS",".KQ")))})


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("input")
    p.add_argument("output")
    a=p.parse_args()
    data=dict(json.loads(line) for line in Path(a.input).read_text().splitlines())
    result=train(data)
    Path(a.output).write_text(json.dumps(result,indent=2)+"\n")
    print(json.dumps(result["validation"]))

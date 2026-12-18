"""Export only numeric tree parameters. Production inference needs no sklearn."""
import json
from pathlib import Path
from learn import fit

models = {}
def export(name, model):
    if name not in ('C', 'T', 'value', 'chance'):
        return
    trees = []
    for (tree,) in model._predictors:
        trees.append([
            [float(n['value'])] if n['is_leaf'] else
            [int(n['feature_idx']), float(n['num_threshold']), int(n['left']), int(n['right'])]
            for n in tree.nodes
        ])
    models[name] = dict(features=list(model.feature_names_in_), bias=model._baseline_prediction.item(), trees=trees)

if __name__ == '__main__':
    fit(export)
    Path('../config/nba_residual.json').write_text(json.dumps(models, separators=(',', ':'))+'\n')

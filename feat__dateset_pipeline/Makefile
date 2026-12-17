PYTHON ?= $(if $(wildcard $(REPO_ROOT)/.venv/bin/python),$(REPO_ROOT)/.venv/bin/python,python)
RUN ?= B-2026-10-26
S1_CONFIG ?= configs/scenario_mix.yaml
# 组长目录方案：原料进 benchmarks/corpus/，中间产物进 run/，考卷进 repo/。
S1_INPUT ?= benchmarks/corpus/synthetic/synthetic_s1_demo.jsonl
REPO_ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))

.PHONY: s1 beir-s1 s1-daily finqa-s1 tatqa-s1

s1:
	$(PYTHON) -m openkb_eval.datasets.builder.s1_corpus.cli \
		--repo-root "$(REPO_ROOT)" \
		--config "$(S1_CONFIG)" \
		--input "$(S1_INPUT)" \
		--run "$(RUN)"

# S1 站会日报：只读 batch_state 与各批次 report，一键生成 Markdown 日报。
DAILY_OUT ?= run/_meta/s1_daily.md

s1-daily:
	$(PYTHON) -m openkb_eval.datasets.builder.s1_corpus.daily_report_cli \
		--data-root "$(REPO_ROOT)/run" \
		--out "$(DAILY_OUT)"

# FinQA 真实语料一键入池：适配器转换 + S1 跑批。
FINQA_SRC ?= benchmarks/finqa_raw/train.json
FINQA_INPUT ?= benchmarks/corpus/public/finqa_s1_50.jsonl
FINQA_CONFIG ?= configs/finqa_s1.yaml
FINQA_LIMIT ?= 50

finqa-s1:
	$(PYTHON) -c "from pathlib import Path; from openkb_eval.datasets.builder.s1_corpus.finqa_adapter import convert_file; convert_file(Path('$(REPO_ROOT)/$(FINQA_SRC)'), Path('$(REPO_ROOT)/$(FINQA_INPUT)'), limit=$(FINQA_LIMIT))"
	$(PYTHON) -m openkb_eval.datasets.builder.s1_corpus.cli \
		--repo-root "$(REPO_ROOT)" \
		--config "$(FINQA_CONFIG)" \
		--input "$(FINQA_INPUT)" \
		--run "$(RUN)"

# TAT-QA 真实语料一键入池：适配器转换 + S1 跑批。
TATQA_SRC ?= benchmarks/tatqa_raw/tatqa_dataset_train.json
TATQA_INPUT ?= benchmarks/corpus/public/tatqa_full_50.jsonl
TATQA_CONFIG ?= configs/tatqa_real_s1.yaml
TATQA_LIMIT ?= 50

tatqa-s1:
	$(PYTHON) -c "from pathlib import Path; from openkb_eval.datasets.builder.s1_corpus.tatqa_adapter import convert_file; convert_file(Path('$(REPO_ROOT)/$(TATQA_SRC)'), Path('$(REPO_ROOT)/$(TATQA_INPUT)'), limit=$(TATQA_LIMIT))"
	$(PYTHON) -m openkb_eval.datasets.builder.s1_corpus.cli \
		--repo-root "$(REPO_ROOT)" \
		--config "$(TATQA_CONFIG)" \
		--input "$(TATQA_INPUT)" \
		--run "$(RUN)"

# FiQA 公共语料最小入池：转换 + S1，独立于合成 demo 的 s1 目标。
BEIR_CORPUS_DIR ?= benchmarks/fiqa/fiqa
BEIR_INPUT ?= benchmarks/corpus/public/fiqa_s1_10.jsonl
BEIR_CONFIG ?= configs/fiqa_s1.yaml
BEIR_LIMIT ?= 10

beir-s1:
	$(PYTHON) -m openkb_eval.datasets.builder.s1_corpus.beir \
		--corpus-dir "$(REPO_ROOT)/$(BEIR_CORPUS_DIR)" \
		--dest "$(REPO_ROOT)/$(BEIR_INPUT)" \
		--limit "$(BEIR_LIMIT)"
	$(PYTHON) -m openkb_eval.datasets.builder.s1_corpus.cli \
		--repo-root "$(REPO_ROOT)" \
		--config "$(BEIR_CONFIG)" \
		--input "$(BEIR_INPUT)" \
		--run "$(RUN)"

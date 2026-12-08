PYTHON ?= python3
PYTHONPATH := src

.PHONY: test demo bench fuzz serve clean

test:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m unittest discover -s tests -p "test_*.py" -v

demo:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m bodyweld_qc_parser.cli demo

bench:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m bodyweld_qc_parser.cli bench --items 600

fuzz:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m bodyweld_qc_parser.cli fuzz --seed 42 --iterations 40

serve:
	PYTHONPATH=$(PYTHONPATH) $(PYTHON) -m bodyweld_qc_parser.cli serve --host 0.0.0.0 --port 8000

clean:
	find src tests -name "__pycache__" -type d -exec rm -rf {} +

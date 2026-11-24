# Notebook builders and offline tests

The notebooks in `..` are generated from these scripts. Edit a script, then regenerate:

    python3 build_01_discovery.py ../01_data_lab_discovery.ipynb
    python3 build_02_label.py     ../02_label_postings_from_l3.ipynb
    python3 build_03_train.py     ../03_train_fill_model.ipynb      # reuses 02's tagged cells: build 02 first
    python3 build_04_simulate.py  ../04_simulator_validation.ipynb

`stub_lab/` is a test double of the Lab's `bmll2` (and of `bmll.reference` / `bmll.time_series`): a small
price-time order book that emits `incremental_book_L3` rows, and a `bmll2.simulation` with an event clock and
random probe fills (enough to exercise notebook 04's control flow, not its numbers). Run a notebook against it, in a fresh folder, in an
environment matching the Lab (Python 3.11, pandas 2.0.3, numpy 1.26, scikit-learn 1.5.1, pyarrow):

    PYTHONPATH=stub_lab python run_notebook.py ../02_label_postings_from_l3.ipynb 99
    PYTHONPATH=stub_lab python run_notebook.py ../03_train_fill_model.ipynb 99
    PYTHONPATH=stub_lab python run_notebook.py ../04_simulator_validation.ipynb 99

`run_notebook.py NB N` executes the first N code cells of a notebook in one namespace.

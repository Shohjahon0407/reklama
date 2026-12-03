# main_yadro/ is itself the `main_yadro` package, so this directory is also reachable as
# `main_yadro.yadro`; importing it under both names would create two copies of every module.
if __name__ != "yadro":
    raise ImportError("import the analysis core as 'yadro', not as 'main_yadro.yadro'")

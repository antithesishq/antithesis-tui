**A Terminal UI for Antithesis Tests, DIY'd with our CLI**

<img width="942" height="720" alt="tui-demo" src="https://github.com/user-attachments/assets/17831e3e-e472-4b8d-bfaf-ea4a2c631d84" />

Humans love the Antithesis GUI. Agents love the Antithesis CLI. And with our CLI, APIs, and your agent, you can make all kinds of custom tooling to use with Antithesis! 

To experiment and inspire with what our APIs make possible today check out this terminal UI wrapping our CLI, built with some helpful agents. 

Pull requests, enhancements, and mad science experiments are welcomed! 

**Installation** 
- Requires Python 3.11 or above and `uv`
- Requires [snouty](https://github.com/antithesishq/snouty) 0.11 or newer, authenticated with `snouty login`

Install as a global tool with `uv`: 
`uv tool install git+ssh://git@github.com/antithesishq/antithesis-tui.git`
To upgrade: `uv tool upgrade atui.` 

Or clone this repo and `uv run atui` from within the repo. Install as a global tool with `uv tool install -e .` within the repo. 

**Usage**
You can use the tui to check out all the runs on your tenant and dive in to property results and logs - just like in our webapp. You can even run arbitrary commands over ssh within the simulation on live runs, just like `snouty exec`. 
```
atui                # list of runs
atui <run_id>       # straight to a run
atui --latest
atui --profile foo  # pick a snouty profile
```





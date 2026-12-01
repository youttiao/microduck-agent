"""The agent that runs on the user's duck.

It polls our website for work and runs a small, fixed set of `robotctl`
commands. The website holds a token that reaches this robot and nothing else;
the machine credentials never leave the robot.
"""

__version__ = "1.0.0"

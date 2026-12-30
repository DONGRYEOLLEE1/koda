Gives one piece of work to a sub-agent. The sub-agent reads, changes and checks files in a conversation of its own and gives back only a report. What it does on the way takes up no room in this conversation.
Use it when there are several pieces of work that do not depend on each other (a list of bugs, the same work in every module, parts that can be built separately). Put what touches the same file into one piece, and call it once for each piece, all in one reply. They then run at the same time as far as possible.
Do not hand over work that is done in a few steps or has to be done in order, do it yourself. When you get the reports, it is you who checks the results and puts them together, writes them into a list or a table, and commits.

Args:
    title: A short name of about twenty characters that shows on the user's screen. Write it in the language of the user's request
    task: The work to hand over. The sub-agent does not know this conversation and sees only the user's request in their own words. Write everything down: what has to be done, where and how, how to check that it is finished, and what must not be touched. The user can open it on the screen, so write it in the language of their request

"""
The tour script.

Each Step names the stage it plays on, what it points at, and what the simulated
app should do once the user clicks.

Keep it short and warm. The reader has never used git, so: no jargon before it
is explained, one idea per step, and two short sentences at most.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from . import fake_data as fd

PROJECTS = "projects"
PROJECT  = "project"

# Chapter keys, in order, with the label shown in the footer.
CHAPTERS: list[tuple[str, str]] = [
    ("getting_started", "Getting started"),
    ("your_project",    "Your project"),
    ("the_picture",     "The picture"),
    ("doing_things",    "Doing things"),
    ("teamwork",        "Teamwork"),
    ("done",            "Done"),
]


@dataclass
class Step:
    chapter: str
    stage: str
    title: str
    body: str
    # Returns the widget to spotlight, a TargetRect, a list of either (the hole
    # covers them all), or None for a step where a click anywhere continues.
    target: Optional[Callable] = None
    # Puts the simulated app into the exact state this step expects. It must be
    # idempotent and complete, never a change relative to the step before —
    # the tour can be walked backwards, so a step is just as likely to be
    # arrived at from the one after it.
    setup: Optional[Callable] = None
    # Runs the moment the user clicks, so the click gets an immediate reaction.
    # The next step's setup() confirms whatever this did.
    after: Optional[Callable] = None


def build_steps(ctx) -> list[Step]:
    """
    `ctx` is the SimulationPage. ctx.projects and ctx.project are the two
    stages; they are rebuilt on every run, so every lookup here is a lambda.
    """
    p = lambda: ctx.projects      # noqa: E731
    v = lambda: ctx.project       # noqa: E731

    return [
        # ── Getting started ─────────────────────────────────────────────────
        Step(
            "getting_started", PROJECTS,
            "Your projects",
            "Everything starts on this screen — one card for each folder you "
            "are keeping versions of. Right now there are none.",
            setup=lambda: p().set_state(),
        ),
        Step(
            "getting_started", PROJECTS,
            "Add a project",
            "A project is just a folder of work. Let us add one.",
            target=lambda: p().track_btn,
            setup=lambda: p().set_state(),
            after=lambda: p().set_state(picker=True),
        ),
        Step(
            "getting_started", PROJECTS,
            "Two ways to add one",
            "A folder already on this computer, or a copy brought down from "
            "GitHub. Have a look at the GitHub side first.",
            target=lambda: p().picker.seg_bar,
            setup=lambda: p().set_state(picker=True, tab="browse"),
            after=lambda: p().picker.set_state(tab="github"),
        ),
        Step(
            "getting_started", PROJECTS,
            "Your GitHub projects are listed for you",
            "Pick one and a copy lands on your Desktop, where you can find it "
            "again afterwards.",
            target=lambda: [p().picker.repo_list, p().picker.dest_row],
            setup=lambda: p().set_state(picker=True, tab="github"),
            after=lambda: p().picker.set_state(tab="github", repo=True),
        ),
        Step(
            "getting_started", PROJECTS,
            "This one is already here",
            "The project for this tour is a folder on your computer, so switch "
            "back to that side.",
            target=lambda: p().picker.seg_browse,
            setup=lambda: p().set_state(picker=True, tab="github", repo=True),
            after=lambda: p().picker.set_state(tab="browse"),
        ),
        Step(
            "getting_started", PROJECTS,
            "Drop the folder in, or click to choose",
            "Any folder works — even one you have never used with Git Dummy "
            "before.",
            target=lambda: p().picker.drop_box,
            setup=lambda: p().set_state(picker=True, tab="browse"),
            after=lambda: p().picker.set_state(tab="browse", picked=True),
        ),
        Step(
            "getting_started", PROJECTS,
            "That is the only setup there is",
            "From now on the app quietly remembers every version of this "
            "folder.",
            target=lambda: p().picker.primary_btn,
            setup=lambda: p().set_state(picker=True, tab="browse", picked=True),
            after=lambda: p().add_card(),
        ),
        Step(
            "getting_started", PROJECTS,
            "There it is",
            "Every project you add gets a card. Open it.",
            target=lambda: p().card,
            setup=lambda: p().set_state(card=True),
        ),

        # ── Your project ────────────────────────────────────────────────────
        Step(
            "your_project", PROJECT,
            "This is your project",
            "Every dot is a version of your folder, oldest on the left. Let us "
            "take the screen apart.",
            setup=lambda: v().set_state(),
        ),
        Step(
            "your_project", PROJECT,
            "The top bar",
            "Your project name, and whether it is backed up to GitHub.",
            target=lambda: v().header,
            setup=lambda: v().set_state(),
        ),
        Step(
            "your_project", PROJECT,
            "Three views",
            "Schema is this picture. Pull Requests is where you and your team "
            "agree on changes.",
            target=lambda: v().tab_bar,
            setup=lambda: v().set_state(),
        ),
        Step(
            "your_project", PROJECT,
            "Getting around",
            "A little map, zoom, and which way history runs. Useful once a "
            "project grows.",
            target=lambda: v().bottom_tools(),
            setup=lambda: v().set_state(),
        ),

        # ── The picture ─────────────────────────────────────────────────────
        Step(
            "the_picture", PROJECT,
            "Each dot is a save point",
            "It holds a snapshot of your whole folder, plus a note saying what "
            "you changed.",
            # Scroll it into view first — in a small window it starts off-screen.
            setup=lambda: v().set_state(focus=fd.C2),
            target=lambda: v().node_rect(fd.C2),
        ),
        Step(
            "the_picture", PROJECT,
            "A flag starts a branch",
            "A branch is a side-track for trying something out, without "
            "disturbing the main version.",
            setup=lambda: v().set_state(focus=fd.F1),
            target=lambda: v().node_rect(fd.F1),
        ),
        Step(
            "the_picture", PROJECT,
            "And here it joins back",
            "When the side-track is ready, it folds back into the main line. "
            "That is called a merge.",
            setup=lambda: v().set_state(focus=fd.C5),
            target=lambda: v().node_rect(fd.C5),
        ),
        Step(
            "the_picture", PROJECT,
            "Solid, hollow, and the red ring",
            "Solid dots are backed up to GitHub, hollow ones are not yet. The "
            "red ring is where you are right now.",
            setup=lambda: v().set_state(focus=fd.C7),
            target=lambda: [v().node_rect(fd.C7), v().node_rect(fd.DEMO_HEAD)],
        ),

        # ── Doing things ────────────────────────────────────────────────────
        Step(
            "doing_things", PROJECT,
            "Click a dot to open it",
            "Any dot will show you what is inside it.",
            setup=lambda: v().set_state(focus=fd.FOCUS_SHA),
            target=lambda: v().node_rect(fd.FOCUS_SHA),
            after=lambda: v().open_panel(fd.FOCUS_SHA),
        ),
        Step(
            "doing_things", PROJECT,
            "What changed",
            "Who saved this, when, and every file they touched. Click a file to "
            "see the before and after.",
            setup=lambda: v().set_state(panel_sha=fd.FOCUS_SHA, focus=fd.FOCUS_SHA),
            target=lambda: v().panel,
        ),
        Step(
            "doing_things", PROJECT,
            "Go back in time",
            "This puts your folder back to how it looked here. Nothing is lost "
            "— you can return to the newest version whenever you like.",
            setup=lambda: v().set_state(panel_sha=fd.FOCUS_SHA, focus=fd.FOCUS_SHA),
            target=lambda: v().panel._goto_btn,
        ),
        Step(
            "doing_things", PROJECT,
            "Start a side-track",
            "Branch off from this point when you want to try an idea and keep "
            "the main version safe.",
            setup=lambda: v().set_state(panel_sha=fd.FOCUS_SHA, focus=fd.FOCUS_SHA),
            target=lambda: v().panel._branch_btn,
        ),
        Step(
            "doing_things", PROJECT,
            "Save your changes",
            "This turns the edits sitting in your folder into a new save point. "
            "It is the thing you will do most.",
            setup=lambda: v().set_state(panel_sha=fd.DEMO_HEAD, focus=fd.DEMO_HEAD),
            target=lambda: v().panel._save_stash_btn,
        ),
        Step(
            "doing_things", PROJECT,
            "Back it up",
            "Upload sends your save points to GitHub, so they are safe and your "
            "team can see them.",
            setup=lambda: v().set_state(panel_sha=fd.DEMO_HEAD, focus=fd.DEMO_HEAD),
            target=lambda: v().panel._push_btn,
        ),

        # ── Teamwork ────────────────────────────────────────────────────────
        Step(
            "teamwork", PROJECT,
            "Working with other people",
            "When someone wants their side-track added to the main version, "
            "they ask first.",
            setup=lambda: v().set_state(),
            target=lambda: v().tab_bar._buttons["collaboration"],
            after=lambda: (v().switch_tab("collaboration"), v().load_prs()),
        ),
        Step(
            "teamwork", PROJECT,
            "That request lives here",
            "Read what changed, say you are happy with it, and merge it in.",
            setup=lambda: (v().set_state(tab="collaboration"), v().load_prs()),
            target=lambda: v().first_pr_row(),
        ),

        # ── Done ────────────────────────────────────────────────────────────
        Step(
            "done", PROJECT,
            "That is everything",
            "You have seen the whole app. One more click.",
            setup=lambda: v().set_state(),
        ),
    ]

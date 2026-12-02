"""Back navigation for a linear interactive question flow."""

import builtins
import sys

from ui import _


class BackOneQuestion(Exception):
    pass


class BackAtFirstQuestion(Exception):
    pass


def run_questionnaire(action):
    """Run action, replaying prior answers when the user goes back one question."""
    answers: list[str] = []
    original_input = builtins.input

    while True:
        cursor = 0

        def question_input(prompt: str = "") -> str:
            nonlocal cursor
            display_prompt = prompt.rstrip()
            if display_prompt.endswith(":"):
                display_prompt = display_prompt[:-1]
            display_prompt += _(" [b=previous]:") + " "
            while True:
                if cursor < len(answers):
                    answer = answers[cursor]
                    sys.stdout.write(display_prompt + answer + "\n")
                else:
                    answer = original_input(display_prompt)

                if answer.strip().casefold() in {"b", "back", "geri"}:
                    if cursor == 0:
                        raise BackAtFirstQuestion
                    del answers[cursor - 1:]
                    raise BackOneQuestion

                if cursor == len(answers):
                    answers.append(answer)
                cursor += 1
                return answer

        builtins.input = question_input
        try:
            return action()
        except BackOneQuestion:
            continue
        finally:
            builtins.input = original_input

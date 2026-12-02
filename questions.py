"""Back navigation for a linear interactive question flow."""

import builtins
import sys

from ui import _


class BackOneQuestion(Exception):
    pass


class BackAtFirstQuestion(Exception):
    pass


_previous_questionnaire = None


def clear_previous_questionnaire() -> None:
    global _previous_questionnaire
    _previous_questionnaire = None


def has_previous_questionnaire() -> bool:
    return _previous_questionnaire is not None


def resume_previous_questionnaire() -> bool:
    """Resume a canceled menu workflow at its last question."""
    global _previous_questionnaire
    if _previous_questionnaire is None:
        return False
    action, answers, remember_if = _previous_questionnaire
    _previous_questionnaire = None
    run_questionnaire(action, remember_if=remember_if, initial_answers=answers[:-1])
    return True


def run_questionnaire(action, *, remember_if=None, initial_answers=None):
    """Run action, replaying prior answers when the user goes back one question."""
    global _previous_questionnaire
    answers: list[str] = list(initial_answers or [])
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
            result = action()
            if remember_if is not None and remember_if(result):
                _previous_questionnaire = (action, answers.copy(), remember_if)
            else:
                _previous_questionnaire = None
            return result
        except BackOneQuestion:
            continue
        finally:
            builtins.input = original_input

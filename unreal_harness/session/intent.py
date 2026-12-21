"""Parse session navigation without loading a task or planner."""
import re

def intent(text):
    value = ' '.join(text.casefold().split()).rstrip('.!…')
    if value in {'дальше', 'продолжи', 'продолжай', 'продолжи работу', 'продолжай работу',
                 'continue', 'resume', 'keep going'}:
        return 'continue'
    if value == '/next':
        return 'advance'
    if re.fullmatch(
            r'(?:я |мы )?(?:проверил[аи]?|проверено|подтверждаю|i (?:checked|verified))'
            r'[, .!—-]+(?:(?:(?:что )?(?!(?:\w+ )*(?:не|нет|нельзя|но|если|без)\b)'
            r'(?:[\w-]+ ){1,6}(?:нормально|работает|хорошо|ок|в порядке|исправно)|it works)[, .!—-]+)?'
            r'(?:(?:можешь |можно )?(?:приступай|приступать|переходи|перейди|перейти) к следующ(?:ей задаче|ему этапу|ему шагу)'
            r'|(?:продолжай|дальше)|(?:go to |proceed to )?(?:the )?next (?:task|stage|step))', value):
        return 'advance'
    if re.search(r'(?:приступай|переходи|перейди) к следующ(?:ей задаче|ему этапу|ему шагу)$', value):
        return 'confirm_transition'
    if (re.search(r'\b(?:почему|что (?:именно |пошло |случилось|не |удалось|было)|какая|какие|в ч[её]м|где|есть ли|why|what|which)\b', value)
            and re.search(r'задач|упал|проверк|подтверд|ошиб|прошл|сбой|случилось|не так|прогресс|останов|не получ|failed|failure|last task|went wrong', value)
            and not re.search(r'\b(?:исправ\w*|сдела\w*|созда\w*|проверь|запусти|измени|продолж\w*|удали|fix|create|run|change)\b', value)):
        return 'explain'
    return 'task'

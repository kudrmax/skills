---
name: youtube-summary
description: Use when a message starts with /youtube-summary, or Max gives a YouTube link and asks for a summary, саммари, конспект or выжимка of the video.
---

# /youtube-summary

## 1. Выгрузить субтитры

Подставь ссылку и запусти:

```bash
URL='<ссылка>'
DIR=$(mktemp -d)
VIDEO_LANG=$(yt-dlp --no-playlist --skip-download --print '%(language)s' "$URL") &&
yt-dlp --no-playlist --skip-download --write-subs --write-auto-subs \
  --sub-langs "$VIDEO_LANG,$VIDEO_LANG-orig" --sub-format json3 \
  -o "$DIR/%(title).100B.%(ext)s" "$URL"
find "$DIR" -name '*.json3' | while read -r f; do
  jq -r '[.events[]?.segs[]?.utf8] | join("")' "$f" > "${f%.json3}.txt"
done
find "$DIR" -name '*.txt' -size +0
```

- Файлов два — бери тот, что без `-orig`.
- Язык видео `NA` или файлов нет — посмотри `yt-dlp --list-subs "$URL"` и скачай субтитры на языке оригинала, указав
  его в `--sub-langs`.

**Ошибка скачивания** — обнови yt-dlp (`brew upgrade yt-dlp`) и повтори один раз.

**Субтитров нет или после обновления снова ошибка** — остановись и напиши об этом Максу: что именно не вышло и текст
ошибки. Не пересказывай видео по названию, описанию или памяти.

## 2. Сделать summary

Прочитай текст субтитров целиком: через Read, диапазонами по 600 строк (`offset`, `limit`) до конца файла. Bash длинный
вывод обрезает, а Read файла больше 40 КБ за один раз блокирует хук.

Сделай summary и отправь его в ответ в виде markdown.

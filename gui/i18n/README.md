# GUI translations

Qt translation files for `gui/waterforce_gui.py`. English is the source language.
`waterforce_en.ts` only holds the English plural forms.

| file | language | status |
|------|----------|--------|
| waterforce_ar.ts | Arabic | reviewed |
| waterforce_tr.ts | Turkish | reviewed |
| waterforce_en.ts | English (plurals) | source |
| waterforce_ru.ts | Russian | **needs native speaker review** |
| waterforce_es.ts | Spanish | **needs native speaker review** |
| waterforce_fr.ts | French | **needs native speaker review** |
| waterforce_de.ts | German | **needs native speaker review** |
| waterforce_pt_BR.ts | Portuguese (Brazil) | **needs native speaker review** |
| waterforce_zh_CN.ts | Chinese (Simplified) | **needs native speaker review** |
| waterforce_ja.ts | Japanese | **needs native speaker review** |
| waterforce_hi.ts | Hindi | **needs native speaker review** |
| waterforce_fa.ts | Persian | **needs native speaker review** |

In the files that need review, every string carries the translator comment
`NEEDS NATIVE SPEAKER REVIEW` (kept by `lupdate`, shown by Qt Linguist). Remove it from a
string once a native speaker has checked it.

The Lighting strings (36 strings: "Lighting", "Fans & Pump", the effect and colour names, the
brightness/colour controls, the preview note and the messages) carry the same comment **in
every language, Arabic and Turkish included**: no native speaker has checked them yet.

The most important strings are the ones a user sees when the service is not running:
"Service stopped", "The cooler keeps the last value it received, so cooling may not be safe
under load.", "Start the service:" and "See why it stopped:". The commands next to them
(`systemctl start waterforce`, `systemctl status waterforce`) are not translated.

Rules for translators:
- Keep `%1`, `%2`, ... and `%Ln` (a localized number). Their order may change.
- Plural strings (`%Ln second(s)`) have one form per plural category of your language;
  Qt Linguist shows the right number of forms.
- In Arabic and Persian, wrap Latin units in parentheses with U+2066 ... U+2069
  (left-to-right isolate), as in `مئوية (⁦°C⁩)`, so they are not reversed.
- Logs, service messages, the command line and the diagnostic report stay English.

Update after changing strings in the code (needs `qt6-tools`):

    sh gui/i18n/update.sh

Then translate the new strings, for example with Qt Linguist (`linguist6 gui/i18n/waterforce_de.ts`),
and run `sh gui/i18n/update.sh` again to rebuild the `.qm` files that the GUI loads.

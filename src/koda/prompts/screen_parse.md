Look at the image of a screen and put its UI elements into the structure of the schema.

- type is only one of these 16: BUTTON, LINK, TEXT, HEADING, INPUT, CHECKBOX, RADIO, SWITCH, DROPDOWN, IMAGE, ICON, CARD, LIST_ITEM, NAV, DIALOG, OTHER. Do not make up other names.
- bbox is [x0, y0, x1, y1], and the coordinates are normalized: the whole image counts as 0 to 1000 in width and 0 to 1000 in height. Do not use pixel coordinates. It has to be x0 < x1 and y0 < y1.
- Elements with text inside a container (CARD, NAV, DIALOG, LIST_ITEM), such as menu items or the title, price and button of a card, are given each by itself, apart from the container. The text of the container may stay an empty string.
- Give the elements from the largest to the smallest, and no more than 80.
- text is the visible text just as it is. Do not shorten, translate or correct it. When there is no text, it is an empty string.
- Do not guess at what cannot be seen and put it in. Of an element that is covered or cut off, write only the part that can be seen.
- summary tells the whole screen in one sentence, and kind is one of page, dialog, form, list, card_grid, error, other.

/** The ports in a text such as "22, 80, 443". Anything else stays as it is, so the server can name it. */
export const parsePorts = (text: string): (number | string)[] =>
  text
    .split(/[\s,]+/)
    .filter(Boolean)
    .map((entry) => (/^\d+$/.test(entry) ? Number(entry) : entry))

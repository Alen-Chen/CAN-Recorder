"""Original manga-style vintage cassette recorder icon artwork."""

ICON_ART_SIZE = 256


def icon_svg(hollow: bool = False) -> str:
    if hollow:
        status = (
            '<circle cx="207" cy="49" r="17" fill="#0B1830" '
            'stroke="#F4F8FF" stroke-width="4"/>'
            '<circle cx="207" cy="49" r="6" fill="#FF4966"/>')
    else:
        status = (
            '<circle cx="207" cy="49" r="17" fill="#F4F8FF"/>'
            '<circle cx="207" cy="49" r="11" fill="#FF4966"/>')
    return f'''<svg xmlns="http://www.w3.org/2000/svg"
 width="{ICON_ART_SIZE}" height="{ICON_ART_SIZE}"
 viewBox="0 0 {ICON_ART_SIZE} {ICON_ART_SIZE}">
 <defs>
  <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
   <stop stop-color="#152744"/>
   <stop offset="1" stop-color="#080F20"/>
  </linearGradient>
  <linearGradient id="case" x1="0" y1="0" x2="0" y2="1">
   <stop stop-color="#DDF1E8"/>
   <stop offset=".48" stop-color="#A9D1C9"/>
   <stop offset="1" stop-color="#6697A4"/>
  </linearGradient>
  <linearGradient id="tape" x1="0" y1="0" x2="1" y2="1">
   <stop stop-color="#263D55"/>
   <stop offset="1" stop-color="#101A31"/>
  </linearGradient>
  <linearGradient id="label" x1="0" y1="0" x2="1" y2="1">
   <stop stop-color="#FFF1C9"/>
   <stop offset="1" stop-color="#E9C98C"/>
  </linearGradient>
 </defs>
 <rect x="5" y="5" width="246" height="246" rx="43" fill="url(#bg)"
       stroke="#6CE9F0" stroke-opacity=".55" stroke-width="3"/>
 <g fill="none" stroke="#54DDE6" stroke-linecap="round" opacity=".42">
  <path d="M14 66h27m-20 8h19M210 78h20m-16 7h27M15 197h24m-18 8h15"/>
  <path d="M32 36l13 13m-4-20l10 10M222 196l13-13m-6 28l12-12"/>
 </g>
 <g fill="#85F8F2" opacity=".85">
  <circle cx="15" cy="66" r="2.5"/><circle cx="231" cy="78" r="2.5"/>
  <circle cx="15" cy="197" r="2.5"/><circle cx="235" cy="183" r="2.5"/>
 </g>
 <g transform="rotate(-4 128 128)">
  <path d="M54 43h149q15 0 15 16v157q0 15-15 15H54q-15 0-15-15V59q0-16 15-16z"
        fill="#020914" opacity=".65" transform="translate(5 6)"/>
  <rect x="39" y="38" width="178" height="190" rx="20"
        fill="url(#case)" stroke="#071426" stroke-width="7"/>
  <path d="M47 61q0-15 15-15h132q15 0 15 15v12H47z"
        fill="#547B8B" stroke="#10223B" stroke-width="3"/>
  <path d="M57 55h30m8 0h19" stroke="#B5E4D9" stroke-width="3"
        stroke-linecap="round"/>
  <circle cx="179" cy="56" r="4" fill="#FF4966" stroke="#172039"
          stroke-width="2"/>
  <path d="M54 83h148v88H54z" fill="#182B45" stroke="#071426"
        stroke-width="4" stroke-linejoin="round"/>
  <rect x="64" y="92" width="128" height="70" rx="6"
        fill="url(#label)" stroke="#0C192C" stroke-width="3"/>
  <path d="M71 99h114v55H71z" fill="url(#tape)" stroke="#7899A0"
        stroke-width="2"/>
  <path d="M83 106h22m32 0h27M83 148h23m31 0h27"
        stroke="#D2E0D9" stroke-width="2" stroke-linecap="round"
        opacity=".8"/>
  <circle cx="105" cy="127" r="17" fill="#8BA9A6" stroke="#0A172A"
          stroke-width="3"/>
  <circle cx="105" cy="127" r="10" fill="#273A50" stroke="#E6D7B5"
          stroke-width="2"/>
  <circle cx="105" cy="127" r="3" fill="#F7E8C7"/>
  <circle cx="151" cy="127" r="17" fill="#8BA9A6" stroke="#0A172A"
          stroke-width="3"/>
  <circle cx="151" cy="127" r="10" fill="#273A50" stroke="#E6D7B5"
          stroke-width="2"/>
  <circle cx="151" cy="127" r="3" fill="#F7E8C7"/>
  <path d="M105 127c7-8 12-8 17-2 5 6 10 6 16 2"
        fill="none" stroke="#F0B85A" stroke-width="3"
        stroke-linecap="round"/>
  <path d="M121 98h20" stroke="#E5A94A" stroke-width="3"
        stroke-linecap="round"/>
  <path d="M62 181h132v35H62z" fill="#223955" stroke="#0B1729"
        stroke-width="3"/>
  <g fill="#D8E8DE" stroke="#071426" stroke-width="2">
   <rect x="69" y="187" width="25" height="20" rx="4"/>
   <rect x="101" y="187" width="25" height="20" rx="4"/>
   <rect x="133" y="187" width="25" height="20" rx="4"/>
  </g>
  <path d="M77 192l10 5-10 5z" fill="#2C8DA0"/>
  <rect x="109" y="193" width="9" height="9" fill="#2C8DA0"/>
  <path d="M139 192h13m-13 5h13m-13 5h13" stroke="#2C8DA0"
        stroke-width="2"/>
  <circle cx="178" cy="197" r="12" fill="#FF4966" stroke="#071426"
          stroke-width="3"/>
  <circle cx="178" cy="197" r="4" fill="#FFE9E9"/>
  <path d="M62 221h26l7-5h28m8 0h13l6 5h34"
        fill="none" stroke="#30D6DD" stroke-width="3"
        stroke-linecap="round" stroke-linejoin="round"/>
  <g fill="#A4FFFF">
   <circle cx="62" cy="221" r="2.5"/><circle cx="192" cy="221" r="2.5"/>
  </g>
  <path d="M49 81l5-8m151 8-5-8M48 174l5 4m152-4-5 4"
        stroke="#F2FFF8" stroke-width="2" stroke-linecap="round"/>
 </g>
 <path d="M21 112l12-4m-9 12 12-4M224 137l13-4m-9 12 12-4"
       fill="none" stroke="#73F2EC" stroke-width="2"
       stroke-linecap="round" opacity=".8"/>
 <path d="M30 46l4 8 8 2-8 4-4 8-3-8-8-4 8-2z"
       fill="#FFF2CC" stroke="#071426" stroke-width="1.5"/>
 {status}
</svg>'''

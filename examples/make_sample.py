# /// script
# requires-python = ">=3.10"
# dependencies = ["playwright>=1.45", "pymupdf>=1.24.10", "markdown-it-py>=3.0", "rapidfuzz>=3.6"]
# ///
"""Builds examples/sample.pdf: a two-page made-up note with deliberate mistakes.

The numbers in Table 1 are real: the FTCS scheme is run below. The text around them is wrong on purpose.
"""
import math
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from margin_review import KATEX, launch  # noqa: E402


def ftcs_error(n: int, r: float, t_end: float) -> tuple[int, float]:
    h = 1 / n
    steps = round(t_end / (r * h * h))
    u = [math.sin(math.pi * i * h) for i in range(n + 1)]
    u[0] = u[n] = 0.0
    for _ in range(steps):
        u = [0.0] + [u[i] + r * (u[i + 1] - 2 * u[i] + u[i - 1]) for i in range(1, n)] + [0.0]
    decay = math.exp(-math.pi ** 2 * steps * r * h * h)
    return steps, max(abs(u[i] - decay * math.sin(math.pi * i * h)) for i in range(n + 1))


rows = ""
for n in (10, 20, 40, 80):
    steps, err = ftcs_error(n, 0.4, 0.1)
    mantissa, exponent = f"{err:.2e}".split("e")
    rows += f"<tr><td>1/{n}</td><td>{steps}</td><td>{mantissa} · 10<sup>{int(exponent)}</sup></td></tr>"

EQ = r"""<div class="eq"><span class="math">%s</span><span class="no">(%d)</span></div>"""

PAGE = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>An explicit scheme for the heat equation</title>
<link rel="stylesheet" href="{KATEX}/katex.min.css"><script src="{KATEX}/katex.min.js"></script>
<script>addEventListener('DOMContentLoaded',()=>document.querySelectorAll('.math').forEach(e=>
katex.render(e.textContent,e,{{displayMode:e.parentNode.className=='eq',output:'html'}})))</script>
<style>
@page{{size:A4;margin:25mm 30mm}}
body{{font:11pt/1.5 Georgia,'Times New Roman',serif;text-align:justify;margin:0}}
h1{{font-size:17pt;text-align:center;margin:0 0 4mm;line-height:1.25}} h2{{font-size:12.5pt;margin:6mm 0 2mm}}
.by{{text-align:center;font-size:10pt;margin-bottom:7mm}} .abs{{margin:0 9mm 6mm;font-size:10pt}}
p{{margin:0 0 2.5mm}} .eq{{position:relative;margin:3mm 0}} .eq .katex-display{{margin:0}}
.no{{position:absolute;right:0;top:50%;transform:translateY(-50%)}}
table{{margin:4mm auto 2mm;border-collapse:collapse;border-top:1px solid;border-bottom:1px solid}}
th{{border-bottom:.5px solid}} td,th{{padding:1mm 6mm;text-align:center}} .cap{{text-align:center;font-size:10pt}}
</style></head><body>
<h1>An explicit scheme for the heat equation</h1>
<div class="by">Sample document. The text is made up and contains deliberate mistakes.</div>
<div class="abs"><b>Abstract.</b> We study the simplest explicit finite-difference scheme for the
one-dimensional heat equation. The scheme is second-order accurate in both time and space, needs no linear
solver and is stable for a wide range of time steps. Numerical experiments confirm the theory.</div>
<h2>1. Problem and scheme</h2>
<p>We consider the heat equation on the unit interval with zero boundary values,</p>
{EQ % (r"\frac{\partial u}{\partial t} = \frac{\partial^2 u}{\partial x^2}, \qquad 0 < x < 1,\; t > 0,", 1)}
<p>and the initial condition <span class="math">u(x,0)=\\sin \\pi x</span>. Let <span class="math">h</span> be the
grid spacing and <span class="math">\\tau</span> the time step. Replacing the time derivative by a forward
difference and the space derivative by a central one gives</p>
{EQ % (r"u_j^{n+1} = u_j^n + r\,\bigl(u_{j+1}^n - 2u_j^n + u_{j-1}^n\bigr), \qquad r = \frac{\tau}{h^2}.", 2)}
<p>Every new value is computed from three known ones, so one step costs a number of operations proportional to
the number of grid points. The method is easy to implement and to run in parallel.</p>
<h2>2. Accuracy</h2>
<p>Substituting the exact solution into the scheme and expanding in Taylor series, we obtain the local
truncation error</p>
{EQ % (r"T_j^n = \frac{\tau}{2}\,\frac{\partial^2 u}{\partial t^2} - \frac{h^2}{12}\,\frac{\partial^4 u}{\partial x^4} + \dots", 3)}
<p>The error therefore vanishes as the grid is refined, and the scheme is consistent.</p>
<h2 style="break-before:page">3. Stability</h2>
<p>We look for solutions of the form <span class="math">u_j^n = G^n e^{{i k j h}}</span>. Substituting this into
the scheme gives the amplification factor</p>
{EQ % (r"G = 1 - 4r \sin^2 \frac{kh}{2}.", 4)}
<p>The solution stays bounded when the absolute value of the factor does not exceed one for every wave
number. It follows that the scheme is stable whenever the ratio r does not exceed one. This condition
is mild, and in practice the time step can be chosen freely.</p>
<h2>4. Numerical experiment</h2>
<p>We computed the solution up to the time 0.1 with the ratio r equal to 0.4 on four grids and compared
it with the exact solution. The largest error at the final time is given in Table 1.</p>
<table><tr><th>h</th><th>Time steps</th><th>Maximum error</th></tr>{rows}</table>
<p class="cap">Table 1. Maximum error at the final time for a fixed ratio r.</p>
<p>Each time the grid spacing is halved, the error drops by a factor of two. This agrees with the
second-order accuracy of the scheme. We also expect the same behaviour for larger ratios, for example
for r equal to 0.8, since the stability condition is still satisfied.</p>
<h2>5. Conclusion</h2>
<p>The explicit scheme is accurate, cheap and stable. We recommend it as the default method for
parabolic problems in any number of dimensions.</p>
</body></html>"""

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, sync_playwright() as p:
    src = Path(tmp) / "sample.html"
    src.write_text(PAGE, encoding="utf-8")
    browser = launch(p, None)
    page = browser.new_page()
    page.goto(src.as_uri(), wait_until="load")
    page.evaluate("document.fonts.ready.then(() => 1)")
    page.pdf(path=str(HERE / "sample.pdf"), prefer_css_page_size=True, print_background=True)
    browser.close()
print("saved", HERE / "sample.pdf")

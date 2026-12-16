# RC cerrada: qué puede entrar

Desde que una RC se lanza, ya no admite trabajo nuevo. Solo entran arreglos de lo que encontraron sus runs y hotfixes.
qg lo hace cumplir en dos sitios: `qg rc add` y el merge a `rc/vNNN`. Decidido por el operador en un grill el 2026-12-14.

## Términos

- **RC cerrada**: la RC que ya no admite trabajo nuevo, solo fixes de sus runs y hotfixes. Evitar: frozen, congelada.
- **Fix de run**: el arreglo de un fallo que encontró un verify o la release de esta RC, con el id de esa run. Evitar: ronda.
- **Hotfix**: un arreglo urgente que no salió de ninguna run de esta RC.

## Por qué

Palabras del operador: «una vez una RC esta cerrada, no se pueden meter mas items salvo errores de la run o hotfixes».
Antes de este cambio qg no lo hacía cumplir en ningún sitio:
- `qg rc add` aceptaba items en cualquier estado;
- cualquier rama se podía mergear a `rc/vNNN`.

Así una RC no dejaba de crecer: la mayoría de sus items entraban después de abrirse.

## Decisiones fijadas

### Cuándo está cerrada: desde `qg rc launch`

| Opción | UX | Correcto | Riesgo | Coste |
|---|---|---|---|---|
| **A. Desde el launch (sale de `open`)** | good | good | good | good |
| B. Con un `qg rc freeze` explícito | mixed | good | mixed | good |
| C. Solo después del deploy | poor | poor | poor | poor |

Por qué no las otras:
- B añade un paso más.
- C es lo de hoy, y es lo que deja crecer una RC sin fin.

Los estados que cuentan como cerrada son `frozen`, `verifying`, `fixing` y `ready`.

### Hotfix: lo declara cualquier sesión, con su motivo

| Opción | UX | Correcto | Riesgo | Coste |
|---|---|---|---|---|
| A. Solo el operador | mixed | good | good | good |
| **B. Cualquier sesión con `--hotfix "motivo"`; queda apuntado en el TODO** | good | mixed | poor | good |
| C. Solo lo que rompe producción, con su id | good | good | mixed | good |

El operador eligió B. El riesgo es que un agente lo use para colar trabajo nuevo. Por eso el motivo queda visible en la cabecera del item en el TODO, para que el operador lo vea.

### Un merge que no es fix ni hotfix, después del cierre: el guard lo rechaza

| Opción | UX | Correcto | Riesgo | Coste |
|---|---|---|---|---|
| **A. El guard rechaza el merge** | good | good | good | good |
| B. Entra y queda marcado en el TODO | mixed | poor | poor | good |

Por qué no B: con solo marcarlo, la rama entra y nadie la saca.

### Cancelar la run de launch no reabre la RC

| Opción | UX | Correcto | Riesgo | Coste |
|---|---|---|---|---|
| **A. Sigue cerrada; se relanza con el mismo alcance** | good | good | good | good |
| B. Cancelar la reabre | mixed | poor | poor | good |

## Cómo queda implementado

**`qg rc add` con la RC cerrada.** Exige una de estas dos opciones:
- `--fix-of RUN`: una run de qg de este repo sobre la rama de la RC, aceptada por el final de su id;
- `--hotfix "motivo"`.

Sin ninguna de las dos, se niega y manda el trabajo nuevo al inbox (`qg rc propose`) para la siguiente RC.

**Merge a `rc/vNNN` con la RC cerrada.** El guard solo deja entrar:
- una rama de un item que tenga `fix_of` o `hotfix`;
- el `fix_branch` de una fila bloqueante.

Cualquier otra rama se rechaza, con el comando que la registraría.

**`qg rc sync` de una run cancelada.** Quita la run de la lista y deja la RC en `fixing`, que sigue cerrada.

## Riesgos

- Los items de fix que entraron antes de este cambio no llevan `fix_of`. Sus ramas ya están dentro, así que no les afecta. Un fix nuevo tiene que llevar `--fix-of`.
- Que una sesión use un hotfix para meter trabajo nuevo. Solo lo frena que el motivo queda visible.

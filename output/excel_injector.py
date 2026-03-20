"""
output/excel_injector.py

Injecte les prix des entreprises dans n'importe quel fichier DPGF modèle Excel.

Principe :
  1. Analyser le fichier modèle pour détecter automatiquement ses colonnes
     (libellé, unité, quantité, PU, total) — sans rien coder en dur
  2. Recopier le fichier tel quel (toutes les lignes, titres, styles, formules)
  3. Juste après la dernière colonne détectée, ajouter pour chaque entreprise :
       - 1 colonne PU entreprise
       - 1 colonne Total (Qté × PU)
  4. Ajouter des colonnes stats (Min, Max, Moy, Alerte) à la fin
"""

import logging
import re
from copy import copy
from pathlib import Path
from typing import Optional

import openpyxl
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from config import SEUIL_ALERTE_ECART
from parsers.structure_detector import analyser_structure, StructureDPGF

logger = logging.getLogger(__name__)

# ─── Styles ───────────────────────────────────────────────────────────────────
def _fill(hex_color):
    return PatternFill("solid", fgColor=hex_color)

BORDER_FIN = Border(
    left=Side(style="thin"), right=Side(style="thin"),
    top=Side(style="thin"),  bottom=Side(style="thin")
)


def injecter_prix_dans_reference(
    chemin_reference: str,
    matchings_par_entreprise: dict,
    chemin_sortie: str,
    structure: StructureDPGF = None
) -> str:
    """
    Point d'entrée principal.

    Paramètres :
        chemin_reference         : fichier DPGF vierge fourni par l'utilisateur
        matchings_par_entreprise : {nom_entreprise: [liste de matchings]}
        chemin_sortie            : chemin du fichier Excel à créer
        structure                : structure détectée (optionnel, détectée auto si absent)
    """
    entreprises = list(matchings_par_entreprise.keys())
    if not entreprises:
        import shutil
        shutil.copy2(chemin_reference, chemin_sortie)
        return chemin_sortie

    # Détecter la structure du modèle si pas fournie
    if structure is None or not structure.est_valide():
        structure = analyser_structure(chemin_reference)
        logger.info(f"Structure détectée : méthode={structure.methode} "
                    f"confiance={structure.confiance:.0%} mapping={structure.mapping}")

    if not structure.est_valide():
        logger.error("Structure du modèle non reconnue — impossible d'injecter")
        import shutil
        shutil.copy2(chemin_reference, chemin_sortie)
        return chemin_sortie

    # Ouvrir le modèle (avec formules, pas les valeurs calculées)
    wb = openpyxl.load_workbook(chemin_reference, data_only=False)

    for ws in wb.worksheets:
        _traiter_feuille(ws, structure, matchings_par_entreprise, entreprises)

    wb.save(chemin_sortie)
    logger.info(f"Fichier enregistré : {chemin_sortie}")
    return chemin_sortie


def _traiter_feuille(ws, structure: StructureDPGF,
                     matchings: dict, entreprises: list):
    """
    Modifie la feuille en place :
    - Insère les colonnes entreprises juste après la dernière colonne du modèle
    - Remplit les prix pour chaque ligne de poste
    - Ajoute les colonnes stats
    """
    mapping       = structure.mapping
    ligne_header  = structure.ligne_entete + 1      # 1-based openpyxl
    ligne_debut   = structure.ligne_debut_data + 1  # 1-based openpyxl

    # Colonne d'insertion = juste après la dernière colonne du mapping (1-based)
    derniere_col  = max(mapping.values()) + 1       # 1-based
    col_insertion = derniere_col + 1                # 1-based, 1ère col entreprise

    nb_ent        = len(entreprises)
    # Chaque entreprise = 2 colonnes (PU + Total), + 4 stats (Min, Max, Moy, Alerte)
    nb_ajout      = nb_ent * 2 + 4

    # Insérer les colonnes vides
    ws.insert_cols(col_insertion, nb_ajout)

    # Colonnes 1-based après insertion (le mapping lui-même n'a pas bougé
    # car on a inséré APRÈS la dernière colonne du mapping)
    col_pu_modele  = mapping['prix_unitaire'] + 1       # 1-based
    col_qte_modele = (mapping.get('quantite') or
                      mapping.get('quantite_ref')) 
    col_qte_1based = col_qte_modele + 1 if col_qte_modele is not None else None

    # ── Ligne d'en-tête des colonnes ajoutées ────────────────────────────────
    for j, nom_ent in enumerate(entreprises):
        nom_c = _nom_court(nom_ent)

        col_pu_ent  = col_insertion + j * 2          # 1-based
        col_tot_ent = col_insertion + j * 2 + 1      # 1-based

        _ecrire_header(ws, ligne_header, col_pu_ent,
                       f"{nom_c}\nPU (€)", "2E75B6")
        _ecrire_header(ws, ligne_header, col_tot_ent,
                       f"{nom_c}\nTotal (€)", "4472C4")

        ws.column_dimensions[get_column_letter(col_pu_ent)].width  = 14
        ws.column_dimensions[get_column_letter(col_tot_ent)].width = 14

    col_stats = col_insertion + nb_ent * 2   # 1-based, début des stats
    for k, label in enumerate(["Min PU (€)", "Max PU (€)", "Moy. PU (€)", "ALERTE"]):
        _ecrire_header(ws, ligne_header, col_stats + k, label, "595959")
        ws.column_dimensions[get_column_letter(col_stats + k)].width = 13

    # Hauteur ligne header
    if ws.row_dimensions[ligne_header].height:
        ws.row_dimensions[ligne_header].height = max(
            ws.row_dimensions[ligne_header].height or 15, 32
        )

    # ── Lignes de données ─────────────────────────────────────────────────────
    col_libelle_1 = mapping['libelle'] + 1   # 1-based

    for row_idx in range(ligne_debut, ws.max_row + 1):

        libelle = str(ws.cell(row=row_idx, column=col_libelle_1).value or "").strip()
        if not libelle:
            continue

        # Quantité de référence (pour calculer le total)
        qte = None
        if col_qte_1based:
            v = ws.cell(row=row_idx, column=col_qte_1based).value
            if isinstance(v, (int, float)) and v > 0:
                qte = float(v)

        # Remplir chaque entreprise
        prix_pu_valides = []

        for j, nom_ent in enumerate(entreprises):
            col_pu_ent  = col_insertion + j * 2       # 1-based
            col_tot_ent = col_insertion + j * 2 + 1   # 1-based

            c_pu  = ws.cell(row=row_idx, column=col_pu_ent)
            c_tot = ws.cell(row=row_idx, column=col_tot_ent)

            # Reprendre le style de la cellule PU du modèle comme base
            cell_pu_modele = ws.cell(row=row_idx, column=col_pu_modele)
            _copier_style(cell_pu_modele, c_pu)
            _copier_style(cell_pu_modele, c_tot)
            c_pu.border  = BORDER_FIN
            c_tot.border = BORDER_FIN
            c_pu.number_format  = "#,##0.00"
            c_tot.number_format = "#,##0.00"
            c_pu.alignment  = Alignment(horizontal="right", vertical="center")
            c_tot.alignment = Alignment(horizontal="right", vertical="center")

            # Chercher le matching
            ml = matchings.get(nom_ent, [])
            m  = _trouver_matching(ml, libelle)

            if m is None or m.get("score_confiance") == "ABSENT":
                c_pu.value      = "ABSENT"
                c_pu.fill       = _fill("DDDDDD")
                c_pu.font       = Font(italic=True, color="888888", size=9)
                c_pu.alignment  = Alignment(horizontal="center")
                c_tot.value     = None
                c_tot.fill      = _fill("DDDDDD")

            else:
                pu = m.get("prix_unitaire_retenu")
                sc = m.get("score_confiance", "ÉLEVÉ")

                c_pu.value = pu

                # Total = quantité × PU
                if pu is not None and qte is not None:
                    c_tot.value = round(qte * pu, 2)
                elif pu is not None:
                    c_tot.value = pu  # pas de quantité → juste le PU

                # Couleur selon niveau de confiance du matching
                if sc == "MOYEN":
                    c_pu.fill  = _fill("FFE5CC")
                    c_tot.fill = _fill("FFE5CC")
                elif sc == "FAIBLE":
                    c_pu.fill  = _fill("FFF0E0")
                    c_tot.fill = _fill("FFF0E0")

                if pu is not None:
                    prix_pu_valides.append(pu)

        # ── Colonnes stats ────────────────────────────────────────────────────
        vals = prix_pu_valides
        if len(vals) >= 2:
            mn  = min(vals)
            mx  = max(vals)
            moy = sum(vals) / len(vals)
            ec  = (mx - mn) / moy if moy > 0 else 0
            al  = ec > SEUIL_ALERTE_ECART

            _cell_stat(ws, row_idx, col_stats,   mn,  _fill("E8F5E9") if not al else None)
            _cell_stat(ws, row_idx, col_stats+1, mx,  _fill("FFCCCC") if al else None)
            _cell_stat(ws, row_idx, col_stats+2, round(moy, 2))

            c_al = ws.cell(row=row_idx, column=col_stats+3,
                           value="⚠ OUI" if al else "NON")
            c_al.border    = BORDER_FIN
            c_al.alignment = Alignment(horizontal="center")
            c_al.font      = Font(
                bold=al, size=9,
                color="CC0000" if al else "2E7D32"
            )
            if al:
                c_al.fill = _fill("FF9999")
                # Colorier en rouge les PU aberrants
                for j in range(nb_ent):
                    col_pu_ent = col_insertion + j * 2
                    v = ws.cell(row=row_idx, column=col_pu_ent).value
                    if isinstance(v, (int, float)) and moy > 0:
                        if abs(v - moy) / moy > SEUIL_ALERTE_ECART:
                            ws.cell(row=row_idx, column=col_pu_ent).fill      = _fill("FFCCCC")
                            ws.cell(row=row_idx, column=col_pu_ent+1).fill    = _fill("FFCCCC")
        else:
            for k in range(4):
                ws.cell(row=row_idx, column=col_stats+k).border = BORDER_FIN

    # Figer les volets
    ws.freeze_panes = ws.cell(
        row=ligne_debut,
        column=mapping.get('libelle', 1) + 2
    )


# ─── Utilitaires ──────────────────────────────────────────────────────────────

def _ecrire_header(ws, row, col, valeur, couleur_hex):
    c = ws.cell(row=row, column=col, value=valeur)
    c.fill      = _fill(couleur_hex)
    c.font      = Font(bold=True, color="FFFFFF", size=9)
    c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    c.border    = BORDER_FIN
    return c


def _cell_stat(ws, row, col, value, fill=None):
    c = ws.cell(row=row, column=col, value=value)
    c.border        = BORDER_FIN
    c.number_format = "#,##0.00"
    c.alignment     = Alignment(horizontal="right", vertical="center")
    if fill: c.fill = fill
    return c


def _copier_style(src, dst):
    """Copie le style d'une cellule source vers une cellule destination."""
    try:
        if src.font:      dst.font      = copy(src.font)
        if src.fill:      dst.fill      = copy(src.fill)
        if src.border:    dst.border    = copy(src.border)
        if src.alignment: dst.alignment = copy(src.alignment)
    except Exception:
        pass


def _trouver_matching(matchings: list, libelle: str) -> Optional[dict]:
    """Trouve le matching pour un libellé donné."""
    libelle = libelle.strip()
    for m in matchings:
        if m.get("poste_reference", {}).get("libelle", "").strip() == libelle:
            return m
    return None


def _nom_court(nom: str) -> str:
    """Raccourcit le nom d'une entreprise pour les en-têtes."""
    n = re.sub(r"^Entreprise_?", "", nom, flags=re.IGNORECASE)
    n = re.sub(r"_(BTP|Construction|Bâtiment|Batiment|SARL|SAS|SA)$",
               "", n, flags=re.IGNORECASE)
    return n.replace("_", " ").strip() or nom

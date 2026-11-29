# -*- coding: utf-8 -*-

################################################################################
## Form generated from reading UI file 'FilterSearchPanel.ui'
##
## Created by: Qt User Interface Compiler version 6.12.0
##
## WARNING! All changes made in this file will be lost when recompiling UI file!
################################################################################

from PySide6.QtCore import (QCoreApplication, QDate, QDateTime, QLocale,
    QMetaObject, QObject, QPoint, QRect,
    QSize, QTime, QUrl, Qt)
from PySide6.QtGui import (QBrush, QColor, QConicalGradient, QCursor,
    QFont, QFontDatabase, QGradient, QIcon,
    QImage, QKeySequence, QLinearGradient, QPainter,
    QPalette, QPixmap, QRadialGradient, QTransform)
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFormLayout,
    QFrame, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QRadioButton, QScrollArea, QSizePolicy,
    QSpacerItem, QSpinBox, QToolButton, QVBoxLayout,
    QWidget)

class Ui_FilterSearchPanel(object):
    def setupUi(self, FilterSearchPanel: QWidget) -> None:
        if not FilterSearchPanel.objectName():
            FilterSearchPanel.setObjectName(u"FilterSearchPanel")
        self.rootLayout = QVBoxLayout(FilterSearchPanel)
        self.rootLayout.setSpacing(0)
        self.rootLayout.setObjectName(u"rootLayout")
        self.rootLayout.setContentsMargins(0, 0, 0, 0)
        self.frameKeyword = QFrame(FilterSearchPanel)
        self.frameKeyword.setObjectName(u"frameKeyword")
        self.frameKeyword.setFrameShape(QFrame.Shape.NoFrame)
        self.keywordLayout = QVBoxLayout(self.frameKeyword)
        self.keywordLayout.setSpacing(6)
        self.keywordLayout.setObjectName(u"keywordLayout")
        self.keywordLayout.setContentsMargins(8, 8, 8, 6)
        self.lineEditSearch = QLineEdit(self.frameKeyword)
        self.lineEditSearch.setObjectName(u"lineEditSearch")
        self.lineEditSearch.setClearButtonEnabled(True)

        self.keywordLayout.addWidget(self.lineEditSearch)

        self.searchOptionsLayout = QHBoxLayout()
        self.searchOptionsLayout.setSpacing(8)
        self.searchOptionsLayout.setObjectName(u"searchOptionsLayout")
        self.searchOptionsLayout.setContentsMargins(0, 0, 0, 0)
        self.checkboxTags = QCheckBox(self.frameKeyword)
        self.checkboxTags.setObjectName(u"checkboxTags")
        self.checkboxTags.setChecked(True)

        self.searchOptionsLayout.addWidget(self.checkboxTags)

        self.checkboxCaption = QCheckBox(self.frameKeyword)
        self.checkboxCaption.setObjectName(u"checkboxCaption")

        self.searchOptionsLayout.addWidget(self.checkboxCaption)

        self.searchOptionsSpacer = QSpacerItem(0, 0, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        self.searchOptionsLayout.addItem(self.searchOptionsSpacer)

        self.radioAnd = QRadioButton(self.frameKeyword)
        self.radioAnd.setObjectName(u"radioAnd")
        self.radioAnd.setChecked(True)

        self.searchOptionsLayout.addWidget(self.radioAnd)

        self.radioOr = QRadioButton(self.frameKeyword)
        self.radioOr.setObjectName(u"radioOr")

        self.searchOptionsLayout.addWidget(self.radioOr)


        self.keywordLayout.addLayout(self.searchOptionsLayout)

        self.favoriteFilterHost = QWidget(self.frameKeyword)
        self.favoriteFilterHost.setObjectName(u"favoriteFilterHost")
        self.favoriteFilterHostLayout = QVBoxLayout(self.favoriteFilterHost)
        self.favoriteFilterHostLayout.setSpacing(0)
        self.favoriteFilterHostLayout.setObjectName(u"favoriteFilterHostLayout")
        self.favoriteFilterHostLayout.setContentsMargins(0, 0, 0, 0)

        self.keywordLayout.addWidget(self.favoriteFilterHost)


        self.rootLayout.addWidget(self.frameKeyword)

        self.frameActiveConditions = QFrame(FilterSearchPanel)
        self.frameActiveConditions.setObjectName(u"frameActiveConditions")
        self.frameActiveConditions.setFrameShape(QFrame.Shape.NoFrame)
        self.activeConditionsLayout = QVBoxLayout(self.frameActiveConditions)
        self.activeConditionsLayout.setSpacing(4)
        self.activeConditionsLayout.setObjectName(u"activeConditionsLayout")
        self.activeConditionsLayout.setContentsMargins(8, 4, 8, 6)
        self.labelActiveConditionsTitle = QLabel(self.frameActiveConditions)
        self.labelActiveConditionsTitle.setObjectName(u"labelActiveConditionsTitle")

        self.activeConditionsLayout.addWidget(self.labelActiveConditionsTitle)

        self.labelNoActiveConditions = QLabel(self.frameActiveConditions)
        self.labelNoActiveConditions.setObjectName(u"labelNoActiveConditions")

        self.activeConditionsLayout.addWidget(self.labelNoActiveConditions)

        self.activeConditionsHost = QWidget(self.frameActiveConditions)
        self.activeConditionsHost.setObjectName(u"activeConditionsHost")
        self.activeConditionsHostLayout = QVBoxLayout(self.activeConditionsHost)
        self.activeConditionsHostLayout.setSpacing(0)
        self.activeConditionsHostLayout.setObjectName(u"activeConditionsHostLayout")
        self.activeConditionsHostLayout.setContentsMargins(0, 0, 0, 0)

        self.activeConditionsLayout.addWidget(self.activeConditionsHost)


        self.rootLayout.addWidget(self.frameActiveConditions)

        self.scrollAreaFilters = QScrollArea(FilterSearchPanel)
        self.scrollAreaFilters.setObjectName(u"scrollAreaFilters")
        self.scrollAreaFilters.setFrameShape(QFrame.Shape.NoFrame)
        self.scrollAreaFilters.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scrollAreaFilters.setWidgetResizable(True)
        self.scrollAreaWidgetContents = QWidget()
        self.scrollAreaWidgetContents.setObjectName(u"scrollAreaWidgetContents")
        self.sectionsLayout = QVBoxLayout(self.scrollAreaWidgetContents)
        self.sectionsLayout.setSpacing(2)
        self.sectionsLayout.setObjectName(u"sectionsLayout")
        self.sectionsLayout.setContentsMargins(4, 4, 4, 4)
        self.toggleImageState = QToolButton(self.scrollAreaWidgetContents)
        self.toggleImageState.setObjectName(u"toggleImageState")
        self.toggleImageState.setCheckable(True)
        self.toggleImageState.setChecked(False)
        self.toggleImageState.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggleImageState.setArrowType(Qt.ArrowType.RightArrow)
        self.toggleImageState.setAutoRaise(True)
        sizePolicy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        sizePolicy.setHorizontalStretch(0)
        sizePolicy.setVerticalStretch(0)
        sizePolicy.setHeightForWidth(self.toggleImageState.sizePolicy().hasHeightForWidth())
        self.toggleImageState.setSizePolicy(sizePolicy)

        self.sectionsLayout.addWidget(self.toggleImageState)

        self.bodyImageState = QWidget(self.scrollAreaWidgetContents)
        self.bodyImageState.setObjectName(u"bodyImageState")
        self.bodyImageState.setVisible(False)
        self.bodyImageStateLayout = QVBoxLayout(self.bodyImageState)
        self.bodyImageStateLayout.setSpacing(4)
        self.bodyImageStateLayout.setObjectName(u"bodyImageStateLayout")
        self.bodyImageStateLayout.setContentsMargins(16, 2, 4, 6)
        self.checkboxOnlyUntagged = QCheckBox(self.bodyImageState)
        self.checkboxOnlyUntagged.setObjectName(u"checkboxOnlyUntagged")

        self.bodyImageStateLayout.addWidget(self.checkboxOnlyUntagged)

        self.checkboxOnlyUncaptioned = QCheckBox(self.bodyImageState)
        self.checkboxOnlyUncaptioned.setObjectName(u"checkboxOnlyUncaptioned")

        self.bodyImageStateLayout.addWidget(self.checkboxOnlyUncaptioned)

        self.checkboxExcludeDuplicates = QCheckBox(self.bodyImageState)
        self.checkboxExcludeDuplicates.setObjectName(u"checkboxExcludeDuplicates")

        self.bodyImageStateLayout.addWidget(self.checkboxExcludeDuplicates)

        self.imageStateFacetsHost = QWidget(self.bodyImageState)
        self.imageStateFacetsHost.setObjectName(u"imageStateFacetsHost")
        self.imageStateFacetsHostLayout = QVBoxLayout(self.imageStateFacetsHost)
        self.imageStateFacetsHostLayout.setSpacing(0)
        self.imageStateFacetsHostLayout.setObjectName(u"imageStateFacetsHostLayout")
        self.imageStateFacetsHostLayout.setContentsMargins(0, 0, 0, 0)

        self.bodyImageStateLayout.addWidget(self.imageStateFacetsHost)


        self.sectionsLayout.addWidget(self.bodyImageState)

        self.toggleRatingScore = QToolButton(self.scrollAreaWidgetContents)
        self.toggleRatingScore.setObjectName(u"toggleRatingScore")
        self.toggleRatingScore.setCheckable(True)
        self.toggleRatingScore.setChecked(False)
        self.toggleRatingScore.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggleRatingScore.setArrowType(Qt.ArrowType.RightArrow)
        self.toggleRatingScore.setAutoRaise(True)
        sizePolicy.setHeightForWidth(self.toggleRatingScore.sizePolicy().hasHeightForWidth())
        self.toggleRatingScore.setSizePolicy(sizePolicy)

        self.sectionsLayout.addWidget(self.toggleRatingScore)

        self.bodyRatingScore = QWidget(self.scrollAreaWidgetContents)
        self.bodyRatingScore.setObjectName(u"bodyRatingScore")
        self.bodyRatingScore.setVisible(False)
        self.bodyRatingScoreLayout = QVBoxLayout(self.bodyRatingScore)
        self.bodyRatingScoreLayout.setSpacing(6)
        self.bodyRatingScoreLayout.setObjectName(u"bodyRatingScoreLayout")
        self.bodyRatingScoreLayout.setContentsMargins(16, 2, 4, 6)
        self.labelRatingHint = QLabel(self.bodyRatingScore)
        self.labelRatingHint.setObjectName(u"labelRatingHint")
        self.labelRatingHint.setWordWrap(True)

        self.bodyRatingScoreLayout.addWidget(self.labelRatingHint)

        self.ratingFormLayout = QFormLayout()
        self.ratingFormLayout.setObjectName(u"ratingFormLayout")
        self.ratingFormLayout.setHorizontalSpacing(8)
        self.ratingFormLayout.setVerticalSpacing(4)
        self.ratingFormLayout.setContentsMargins(0, 0, 0, 0)
        self.labelManualRating = QLabel(self.bodyRatingScore)
        self.labelManualRating.setObjectName(u"labelManualRating")

        self.ratingFormLayout.setWidget(0, QFormLayout.ItemRole.LabelRole, self.labelManualRating)

        self.manualRatingHost = QWidget(self.bodyRatingScore)
        self.manualRatingHost.setObjectName(u"manualRatingHost")
        self.manualRatingHostLayout = QVBoxLayout(self.manualRatingHost)
        self.manualRatingHostLayout.setSpacing(0)
        self.manualRatingHostLayout.setObjectName(u"manualRatingHostLayout")
        self.manualRatingHostLayout.setContentsMargins(0, 0, 0, 0)

        self.ratingFormLayout.setWidget(0, QFormLayout.ItemRole.FieldRole, self.manualRatingHost)

        self.labelAiRating = QLabel(self.bodyRatingScore)
        self.labelAiRating.setObjectName(u"labelAiRating")

        self.ratingFormLayout.setWidget(1, QFormLayout.ItemRole.LabelRole, self.labelAiRating)

        self.aiRatingHost = QWidget(self.bodyRatingScore)
        self.aiRatingHost.setObjectName(u"aiRatingHost")
        self.aiRatingHostLayout = QVBoxLayout(self.aiRatingHost)
        self.aiRatingHostLayout.setSpacing(0)
        self.aiRatingHostLayout.setObjectName(u"aiRatingHostLayout")
        self.aiRatingHostLayout.setContentsMargins(0, 0, 0, 0)

        self.ratingFormLayout.setWidget(1, QFormLayout.ItemRole.FieldRole, self.aiRatingHost)

        self.labelRatingCombine = QLabel(self.bodyRatingScore)
        self.labelRatingCombine.setObjectName(u"labelRatingCombine")

        self.ratingFormLayout.setWidget(2, QFormLayout.ItemRole.LabelRole, self.labelRatingCombine)

        self.ratingCombineHost = QWidget(self.bodyRatingScore)
        self.ratingCombineHost.setObjectName(u"ratingCombineHost")
        self.ratingCombineHostLayout = QVBoxLayout(self.ratingCombineHost)
        self.ratingCombineHostLayout.setSpacing(0)
        self.ratingCombineHostLayout.setObjectName(u"ratingCombineHostLayout")
        self.ratingCombineHostLayout.setContentsMargins(0, 0, 0, 0)

        self.ratingFormLayout.setWidget(2, QFormLayout.ItemRole.FieldRole, self.ratingCombineHost)


        self.bodyRatingScoreLayout.addLayout(self.ratingFormLayout)

        self.labelScore = QLabel(self.bodyRatingScore)
        self.labelScore.setObjectName(u"labelScore")

        self.bodyRatingScoreLayout.addWidget(self.labelScore)

        self.scoreRangeHost = QWidget(self.bodyRatingScore)
        self.scoreRangeHost.setObjectName(u"scoreRangeHost")
        self.scoreRangeHostLayout = QVBoxLayout(self.scoreRangeHost)
        self.scoreRangeHostLayout.setSpacing(0)
        self.scoreRangeHostLayout.setObjectName(u"scoreRangeHostLayout")
        self.scoreRangeHostLayout.setContentsMargins(0, 0, 0, 0)

        self.bodyRatingScoreLayout.addWidget(self.scoreRangeHost)


        self.sectionsLayout.addWidget(self.bodyRatingScore)

        self.toggleResolution = QToolButton(self.scrollAreaWidgetContents)
        self.toggleResolution.setObjectName(u"toggleResolution")
        self.toggleResolution.setCheckable(True)
        self.toggleResolution.setChecked(False)
        self.toggleResolution.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggleResolution.setArrowType(Qt.ArrowType.RightArrow)
        self.toggleResolution.setAutoRaise(True)
        sizePolicy.setHeightForWidth(self.toggleResolution.sizePolicy().hasHeightForWidth())
        self.toggleResolution.setSizePolicy(sizePolicy)

        self.sectionsLayout.addWidget(self.toggleResolution)

        self.bodyResolution = QWidget(self.scrollAreaWidgetContents)
        self.bodyResolution.setObjectName(u"bodyResolution")
        self.bodyResolution.setVisible(False)
        self.bodyResolutionLayout = QVBoxLayout(self.bodyResolution)
        self.bodyResolutionLayout.setSpacing(6)
        self.bodyResolutionLayout.setObjectName(u"bodyResolutionLayout")
        self.bodyResolutionLayout.setContentsMargins(16, 2, 4, 6)
        self.resolutionFormLayout = QFormLayout()
        self.resolutionFormLayout.setObjectName(u"resolutionFormLayout")
        self.resolutionFormLayout.setHorizontalSpacing(8)
        self.resolutionFormLayout.setVerticalSpacing(4)
        self.resolutionFormLayout.setContentsMargins(0, 0, 0, 0)
        self.labelMinResolutionSide = QLabel(self.bodyResolution)
        self.labelMinResolutionSide.setObjectName(u"labelMinResolutionSide")

        self.resolutionFormLayout.setWidget(0, QFormLayout.ItemRole.LabelRole, self.labelMinResolutionSide)

        self.minResolutionSideHost = QWidget(self.bodyResolution)
        self.minResolutionSideHost.setObjectName(u"minResolutionSideHost")
        self.minResolutionSideHostLayout = QVBoxLayout(self.minResolutionSideHost)
        self.minResolutionSideHostLayout.setSpacing(0)
        self.minResolutionSideHostLayout.setObjectName(u"minResolutionSideHostLayout")
        self.minResolutionSideHostLayout.setContentsMargins(0, 0, 0, 0)

        self.resolutionFormLayout.setWidget(0, QFormLayout.ItemRole.FieldRole, self.minResolutionSideHost)

        self.labelMinResolution = QLabel(self.bodyResolution)
        self.labelMinResolution.setObjectName(u"labelMinResolution")

        self.resolutionFormLayout.setWidget(1, QFormLayout.ItemRole.LabelRole, self.labelMinResolution)

        self.comboMinResolution = QComboBox(self.bodyResolution)
        self.comboMinResolution.setObjectName(u"comboMinResolution")

        self.resolutionFormLayout.setWidget(1, QFormLayout.ItemRole.FieldRole, self.comboMinResolution)

        self.labelMinResolutionCustom = QLabel(self.bodyResolution)
        self.labelMinResolutionCustom.setObjectName(u"labelMinResolutionCustom")

        self.resolutionFormLayout.setWidget(2, QFormLayout.ItemRole.LabelRole, self.labelMinResolutionCustom)

        self.spinMinResolution = QSpinBox(self.bodyResolution)
        self.spinMinResolution.setObjectName(u"spinMinResolution")
        self.spinMinResolution.setMinimum(1)
        self.spinMinResolution.setMaximum(65535)
        self.spinMinResolution.setValue(1024)

        self.resolutionFormLayout.setWidget(2, QFormLayout.ItemRole.FieldRole, self.spinMinResolution)


        self.bodyResolutionLayout.addLayout(self.resolutionFormLayout)

        self.labelResolutionHint = QLabel(self.bodyResolution)
        self.labelResolutionHint.setObjectName(u"labelResolutionHint")
        self.labelResolutionHint.setWordWrap(True)

        self.bodyResolutionLayout.addWidget(self.labelResolutionHint)


        self.sectionsLayout.addWidget(self.bodyResolution)

        self.toggleDate = QToolButton(self.scrollAreaWidgetContents)
        self.toggleDate.setObjectName(u"toggleDate")
        self.toggleDate.setCheckable(True)
        self.toggleDate.setChecked(False)
        self.toggleDate.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggleDate.setArrowType(Qt.ArrowType.RightArrow)
        self.toggleDate.setAutoRaise(True)
        sizePolicy.setHeightForWidth(self.toggleDate.sizePolicy().hasHeightForWidth())
        self.toggleDate.setSizePolicy(sizePolicy)

        self.sectionsLayout.addWidget(self.toggleDate)

        self.bodyDate = QWidget(self.scrollAreaWidgetContents)
        self.bodyDate.setObjectName(u"bodyDate")
        self.bodyDate.setVisible(False)
        self.bodyDateLayout = QVBoxLayout(self.bodyDate)
        self.bodyDateLayout.setSpacing(6)
        self.bodyDateLayout.setObjectName(u"bodyDateLayout")
        self.bodyDateLayout.setContentsMargins(16, 2, 4, 6)
        self.datePresetHost = QWidget(self.bodyDate)
        self.datePresetHost.setObjectName(u"datePresetHost")
        self.datePresetHostLayout = QVBoxLayout(self.datePresetHost)
        self.datePresetHostLayout.setSpacing(0)
        self.datePresetHostLayout.setObjectName(u"datePresetHostLayout")
        self.datePresetHostLayout.setContentsMargins(0, 0, 0, 0)

        self.bodyDateLayout.addWidget(self.datePresetHost)

        self.frameDateRange = QFrame(self.bodyDate)
        self.frameDateRange.setObjectName(u"frameDateRange")
        self.frameDateRange.setVisible(False)
        self.frameDateRange.setFrameShape(QFrame.Shape.NoFrame)
        self.frameDateRangeLayout = QVBoxLayout(self.frameDateRange)
        self.frameDateRangeLayout.setSpacing(0)
        self.frameDateRangeLayout.setObjectName(u"frameDateRangeLayout")
        self.frameDateRangeLayout.setContentsMargins(0, 0, 0, 0)
        self.dateRangeSliderHost = QWidget(self.frameDateRange)
        self.dateRangeSliderHost.setObjectName(u"dateRangeSliderHost")
        self.dateRangeSliderHostLayout = QVBoxLayout(self.dateRangeSliderHost)
        self.dateRangeSliderHostLayout.setSpacing(0)
        self.dateRangeSliderHostLayout.setObjectName(u"dateRangeSliderHostLayout")
        self.dateRangeSliderHostLayout.setContentsMargins(0, 0, 0, 0)

        self.frameDateRangeLayout.addWidget(self.dateRangeSliderHost)


        self.bodyDateLayout.addWidget(self.frameDateRange)

        self.dateHistogramHost = QWidget(self.bodyDate)
        self.dateHistogramHost.setObjectName(u"dateHistogramHost")
        self.dateHistogramHostLayout = QVBoxLayout(self.dateHistogramHost)
        self.dateHistogramHostLayout.setSpacing(0)
        self.dateHistogramHostLayout.setObjectName(u"dateHistogramHostLayout")
        self.dateHistogramHostLayout.setContentsMargins(0, 0, 0, 0)

        self.bodyDateLayout.addWidget(self.dateHistogramHost)


        self.sectionsLayout.addWidget(self.bodyDate)

        self.toggleDataset = QToolButton(self.scrollAreaWidgetContents)
        self.toggleDataset.setObjectName(u"toggleDataset")
        self.toggleDataset.setCheckable(True)
        self.toggleDataset.setChecked(False)
        self.toggleDataset.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggleDataset.setArrowType(Qt.ArrowType.RightArrow)
        self.toggleDataset.setAutoRaise(True)
        sizePolicy.setHeightForWidth(self.toggleDataset.sizePolicy().hasHeightForWidth())
        self.toggleDataset.setSizePolicy(sizePolicy)

        self.sectionsLayout.addWidget(self.toggleDataset)

        self.bodyDataset = QWidget(self.scrollAreaWidgetContents)
        self.bodyDataset.setObjectName(u"bodyDataset")
        self.bodyDataset.setVisible(False)
        self.bodyDatasetLayout = QVBoxLayout(self.bodyDataset)
        self.bodyDatasetLayout.setSpacing(6)
        self.bodyDatasetLayout.setObjectName(u"bodyDatasetLayout")
        self.bodyDatasetLayout.setContentsMargins(16, 2, 4, 6)
        self.datasetFormLayout = QFormLayout()
        self.datasetFormLayout.setObjectName(u"datasetFormLayout")
        self.datasetFormLayout.setHorizontalSpacing(8)
        self.datasetFormLayout.setVerticalSpacing(4)
        self.datasetFormLayout.setContentsMargins(0, 0, 0, 0)
        self.labelDataset = QLabel(self.bodyDataset)
        self.labelDataset.setObjectName(u"labelDataset")

        self.datasetFormLayout.setWidget(0, QFormLayout.ItemRole.LabelRole, self.labelDataset)

        self.comboDataset = QComboBox(self.bodyDataset)
        self.comboDataset.setObjectName(u"comboDataset")

        self.datasetFormLayout.setWidget(0, QFormLayout.ItemRole.FieldRole, self.comboDataset)

        self.labelDatasetVersion = QLabel(self.bodyDataset)
        self.labelDatasetVersion.setObjectName(u"labelDatasetVersion")

        self.datasetFormLayout.setWidget(1, QFormLayout.ItemRole.LabelRole, self.labelDatasetVersion)

        self.comboDatasetVersion = QComboBox(self.bodyDataset)
        self.comboDatasetVersion.setObjectName(u"comboDatasetVersion")

        self.datasetFormLayout.setWidget(1, QFormLayout.ItemRole.FieldRole, self.comboDatasetVersion)


        self.bodyDatasetLayout.addLayout(self.datasetFormLayout)

        self.labelDatasetHint = QLabel(self.bodyDataset)
        self.labelDatasetHint.setObjectName(u"labelDatasetHint")
        self.labelDatasetHint.setWordWrap(True)

        self.bodyDatasetLayout.addWidget(self.labelDatasetHint)


        self.sectionsLayout.addWidget(self.bodyDataset)

        self.toggleModel = QToolButton(self.scrollAreaWidgetContents)
        self.toggleModel.setObjectName(u"toggleModel")
        self.toggleModel.setCheckable(True)
        self.toggleModel.setChecked(False)
        self.toggleModel.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggleModel.setArrowType(Qt.ArrowType.RightArrow)
        self.toggleModel.setAutoRaise(True)
        sizePolicy.setHeightForWidth(self.toggleModel.sizePolicy().hasHeightForWidth())
        self.toggleModel.setSizePolicy(sizePolicy)

        self.sectionsLayout.addWidget(self.toggleModel)

        self.bodyModel = QWidget(self.scrollAreaWidgetContents)
        self.bodyModel.setObjectName(u"bodyModel")
        self.bodyModel.setVisible(False)
        self.bodyModelLayout = QVBoxLayout(self.bodyModel)
        self.bodyModelLayout.setSpacing(4)
        self.bodyModelLayout.setObjectName(u"bodyModelLayout")
        self.bodyModelLayout.setContentsMargins(16, 2, 4, 6)
        self.modelFacetsHost = QWidget(self.bodyModel)
        self.modelFacetsHost.setObjectName(u"modelFacetsHost")
        self.modelFacetsHostLayout = QVBoxLayout(self.modelFacetsHost)
        self.modelFacetsHostLayout.setSpacing(0)
        self.modelFacetsHostLayout.setObjectName(u"modelFacetsHostLayout")
        self.modelFacetsHostLayout.setContentsMargins(0, 0, 0, 0)

        self.bodyModelLayout.addWidget(self.modelFacetsHost)


        self.sectionsLayout.addWidget(self.bodyModel)

        self.toggleGeneration = QToolButton(self.scrollAreaWidgetContents)
        self.toggleGeneration.setObjectName(u"toggleGeneration")
        self.toggleGeneration.setCheckable(True)
        self.toggleGeneration.setChecked(False)
        self.toggleGeneration.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggleGeneration.setArrowType(Qt.ArrowType.RightArrow)
        self.toggleGeneration.setAutoRaise(True)
        sizePolicy.setHeightForWidth(self.toggleGeneration.sizePolicy().hasHeightForWidth())
        self.toggleGeneration.setSizePolicy(sizePolicy)

        self.sectionsLayout.addWidget(self.toggleGeneration)

        self.bodyGeneration = QWidget(self.scrollAreaWidgetContents)
        self.bodyGeneration.setObjectName(u"bodyGeneration")
        self.bodyGeneration.setVisible(False)
        self.bodyGenerationLayout = QVBoxLayout(self.bodyGeneration)
        self.bodyGenerationLayout.setSpacing(4)
        self.bodyGenerationLayout.setObjectName(u"bodyGenerationLayout")
        self.bodyGenerationLayout.setContentsMargins(16, 2, 4, 6)
        self.generationFormLayout = QFormLayout()
        self.generationFormLayout.setObjectName(u"generationFormLayout")
        self.generationFormLayout.setHorizontalSpacing(8)
        self.generationFormLayout.setVerticalSpacing(4)
        self.generationFormLayout.setContentsMargins(0, 0, 0, 0)
        self.labelGenerationStatus = QLabel(self.bodyGeneration)
        self.labelGenerationStatus.setObjectName(u"labelGenerationStatus")

        self.generationFormLayout.setWidget(0, QFormLayout.ItemRole.LabelRole, self.labelGenerationStatus)

        self.comboGenerationStatus = QComboBox(self.bodyGeneration)
        self.comboGenerationStatus.setObjectName(u"comboGenerationStatus")

        self.generationFormLayout.setWidget(0, QFormLayout.ItemRole.FieldRole, self.comboGenerationStatus)

        self.labelGenerationTool = QLabel(self.bodyGeneration)
        self.labelGenerationTool.setObjectName(u"labelGenerationTool")

        self.generationFormLayout.setWidget(1, QFormLayout.ItemRole.LabelRole, self.labelGenerationTool)

        self.comboGenerationTool = QComboBox(self.bodyGeneration)
        self.comboGenerationTool.setObjectName(u"comboGenerationTool")

        self.generationFormLayout.setWidget(1, QFormLayout.ItemRole.FieldRole, self.comboGenerationTool)

        self.labelGenerationModel = QLabel(self.bodyGeneration)
        self.labelGenerationModel.setObjectName(u"labelGenerationModel")

        self.generationFormLayout.setWidget(2, QFormLayout.ItemRole.LabelRole, self.labelGenerationModel)

        self.lineEditGenerationModel = QLineEdit(self.bodyGeneration)
        self.lineEditGenerationModel.setObjectName(u"lineEditGenerationModel")

        self.generationFormLayout.setWidget(2, QFormLayout.ItemRole.FieldRole, self.lineEditGenerationModel)

        self.labelGenerationLora = QLabel(self.bodyGeneration)
        self.labelGenerationLora.setObjectName(u"labelGenerationLora")

        self.generationFormLayout.setWidget(3, QFormLayout.ItemRole.LabelRole, self.labelGenerationLora)

        self.lineEditGenerationLora = QLineEdit(self.bodyGeneration)
        self.lineEditGenerationLora.setObjectName(u"lineEditGenerationLora")

        self.generationFormLayout.setWidget(3, QFormLayout.ItemRole.FieldRole, self.lineEditGenerationLora)

        self.labelGenerationPrompt = QLabel(self.bodyGeneration)
        self.labelGenerationPrompt.setObjectName(u"labelGenerationPrompt")

        self.generationFormLayout.setWidget(4, QFormLayout.ItemRole.LabelRole, self.labelGenerationPrompt)

        self.lineEditGenerationPrompt = QLineEdit(self.bodyGeneration)
        self.lineEditGenerationPrompt.setObjectName(u"lineEditGenerationPrompt")

        self.generationFormLayout.setWidget(4, QFormLayout.ItemRole.FieldRole, self.lineEditGenerationPrompt)


        self.bodyGenerationLayout.addLayout(self.generationFormLayout)


        self.sectionsLayout.addWidget(self.bodyGeneration)

        self.sectionsSpacer = QSpacerItem(0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)

        self.sectionsLayout.addItem(self.sectionsSpacer)

        self.scrollAreaFilters.setWidget(self.scrollAreaWidgetContents)

        self.rootLayout.addWidget(self.scrollAreaFilters)

        self.frameFooter = QFrame(FilterSearchPanel)
        self.frameFooter.setObjectName(u"frameFooter")
        self.frameFooter.setFrameShape(QFrame.Shape.NoFrame)
        self.footerLayout = QVBoxLayout(self.frameFooter)
        self.footerLayout.setSpacing(4)
        self.footerLayout.setObjectName(u"footerLayout")
        self.footerLayout.setContentsMargins(8, 6, 8, 8)
        self.countEstimateHost = QWidget(self.frameFooter)
        self.countEstimateHost.setObjectName(u"countEstimateHost")
        self.countEstimateHostLayout = QVBoxLayout(self.countEstimateHost)
        self.countEstimateHostLayout.setSpacing(0)
        self.countEstimateHostLayout.setObjectName(u"countEstimateHostLayout")
        self.countEstimateHostLayout.setContentsMargins(0, 0, 0, 0)

        self.footerLayout.addWidget(self.countEstimateHost)

        self.footerButtonsLayout = QHBoxLayout()
        self.footerButtonsLayout.setSpacing(6)
        self.footerButtonsLayout.setObjectName(u"footerButtonsLayout")
        self.footerButtonsLayout.setContentsMargins(0, 0, 0, 0)
        self.labelPendingChanges = QLabel(self.frameFooter)
        self.labelPendingChanges.setObjectName(u"labelPendingChanges")
        self.labelPendingChanges.setVisible(False)

        self.footerButtonsLayout.addWidget(self.labelPendingChanges)

        self.footerButtonsSpacer = QSpacerItem(0, 0, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        self.footerButtonsLayout.addItem(self.footerButtonsSpacer)

        self.buttonClear = QPushButton(self.frameFooter)
        self.buttonClear.setObjectName(u"buttonClear")

        self.footerButtonsLayout.addWidget(self.buttonClear)

        self.buttonApply = QPushButton(self.frameFooter)
        self.buttonApply.setObjectName(u"buttonApply")

        self.footerButtonsLayout.addWidget(self.buttonApply)


        self.footerLayout.addLayout(self.footerButtonsLayout)

        self.progressHost = QWidget(self.frameFooter)
        self.progressHost.setObjectName(u"progressHost")
        self.progressHostLayout = QVBoxLayout(self.progressHost)
        self.progressHostLayout.setSpacing(0)
        self.progressHostLayout.setObjectName(u"progressHostLayout")
        self.progressHostLayout.setContentsMargins(0, 0, 0, 0)

        self.footerLayout.addWidget(self.progressHost)


        self.rootLayout.addWidget(self.frameFooter)


        self.retranslateUi(FilterSearchPanel)

        self.buttonApply.setDefault(True)


        QMetaObject.connectSlotsByName(FilterSearchPanel)
    # setupUi

    def retranslateUi(self, FilterSearchPanel: QWidget) -> None:
        FilterSearchPanel.setWindowTitle(QCoreApplication.translate("FilterSearchPanel", u"Filter Search Panel", None))
        self.lineEditSearch.setPlaceholderText(QCoreApplication.translate("FilterSearchPanel", u"\u30bf\u30b0\u3084\u30ad\u30e3\u30d7\u30b7\u30e7\u30f3\u3092\u5165\u529b\uff08\u30ab\u30f3\u30de\u533a\u5207\u308a\u3001-tag \u3067\u9664\u5916\uff09", None))
#if QT_CONFIG(tooltip)
        self.lineEditSearch.setToolTip(QCoreApplication.translate("FilterSearchPanel", u"\u30bf\u30b0\u3084\u30ad\u30e3\u30d7\u30b7\u30e7\u30f3\u3092\u5165\u529b\uff08\u30ab\u30f3\u30de\u533a\u5207\u308a\u3001-tag \u3067\u9664\u5916\uff09\u3002Enter \u3067\u691c\u7d22\u3057\u307e\u3059", None))
#endif // QT_CONFIG(tooltip)
        self.checkboxTags.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30bf\u30b0", None))
        self.checkboxCaption.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30ad\u30e3\u30d7\u30b7\u30e7\u30f3", None))
        self.radioAnd.setText(QCoreApplication.translate("FilterSearchPanel", u"\u3059\u3079\u3066\u542b\u3080", None))
#if QT_CONFIG(tooltip)
        self.radioAnd.setToolTip(QCoreApplication.translate("FilterSearchPanel", u"\u8907\u6570\u306e\u30ad\u30fc\u30ef\u30fc\u30c9\u3092\u3059\u3079\u3066\u542b\u3080\u753b\u50cf", None))
#endif // QT_CONFIG(tooltip)
        self.radioOr.setText(QCoreApplication.translate("FilterSearchPanel", u"\u3044\u305a\u308c\u304b\u542b\u3080", None))
#if QT_CONFIG(tooltip)
        self.radioOr.setToolTip(QCoreApplication.translate("FilterSearchPanel", u"\u8907\u6570\u306e\u30ad\u30fc\u30ef\u30fc\u30c9\u306e\u3069\u308c\u304b\u3092\u542b\u3080\u753b\u50cf", None))
#endif // QT_CONFIG(tooltip)
        self.labelActiveConditionsTitle.setText(QCoreApplication.translate("FilterSearchPanel", u"\u52b9\u3044\u3066\u3044\u308b\u6761\u4ef6\uff08\u00d7 \u3067\u5916\u3059\uff09", None))
        self.labelNoActiveConditions.setText(QCoreApplication.translate("FilterSearchPanel", u"\u306a\u3057\uff08\u3059\u3079\u3066\u306e\u753b\u50cf\u304c\u5bfe\u8c61\uff09", None))
        self.toggleImageState.setText(QCoreApplication.translate("FilterSearchPanel", u"\u753b\u50cf\u306e\u72b6\u614b", None))
        self.checkboxOnlyUntagged.setText(QCoreApplication.translate("FilterSearchPanel", u"\u672a\u30bf\u30b0\u306e\u307f", None))
        self.checkboxOnlyUncaptioned.setText(QCoreApplication.translate("FilterSearchPanel", u"\u672a\u30ad\u30e3\u30d7\u30b7\u30e7\u30f3\u306e\u307f", None))
        self.checkboxExcludeDuplicates.setText(QCoreApplication.translate("FilterSearchPanel", u"\u91cd\u8907\u3092\u9664\u5916", None))
        self.toggleRatingScore.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30ec\u30fc\u30c6\u30a3\u30f3\u30b0\u3068\u30b9\u30b3\u30a2", None))
        self.labelRatingHint.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30ec\u30fc\u30c6\u30a3\u30f3\u30b0\u3092\u9078\u3070\u306a\u3051\u308c\u3070\u3001R / X / XXX \u3092\u542b\u3080\u3059\u3079\u3066\u306e\u753b\u50cf\u3092\u8868\u793a\u3057\u307e\u3059\u3002\u300c\u672a\u8a2d\u5b9a\u300d\u306f\u30ec\u30fc\u30c6\u30a3\u30f3\u30b0\u304c\u7121\u3044\u753b\u50cf\u3060\u3051\u3092\u9078\u3073\u307e\u3059\u3002", None))
        self.labelManualRating.setText(QCoreApplication.translate("FilterSearchPanel", u"\u624b\u52d5:", None))
        self.labelAiRating.setText(QCoreApplication.translate("FilterSearchPanel", u"AI:", None))
        self.labelRatingCombine.setText(QCoreApplication.translate("FilterSearchPanel", u"\u624b\u52d5\u3068 AI:", None))
        self.labelScore.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30b9\u30b3\u30a2\u7bc4\u56f2", None))
        self.toggleResolution.setText(QCoreApplication.translate("FilterSearchPanel", u"\u89e3\u50cf\u5ea6", None))
        self.labelMinResolutionSide.setText(QCoreApplication.translate("FilterSearchPanel", u"\u57fa\u6e96:", None))
        self.labelMinResolution.setText(QCoreApplication.translate("FilterSearchPanel", u"\u6700\u4f4e:", None))
#if QT_CONFIG(tooltip)
        self.comboMinResolution.setToolTip(QCoreApplication.translate("FilterSearchPanel", u"\u5143\u753b\u50cf\u306e\u3053\u306e\u30b5\u30a4\u30ba\u672a\u6e80\u3092\u9664\u5916\u3057\u307e\u3059", None))
#endif // QT_CONFIG(tooltip)
        self.labelMinResolutionCustom.setText(QCoreApplication.translate("FilterSearchPanel", u"\u4efb\u610f (px):", None))
        self.spinMinResolution.setSuffix(QCoreApplication.translate("FilterSearchPanel", u" px", None))
        self.labelResolutionHint.setText(QCoreApplication.translate("FilterSearchPanel", u"\u5143\u753b\u50cf\u306e\u77ed\u8fba\uff08\u307e\u305f\u306f\u9577\u8fba\uff09\u304c\u6307\u5b9a\u5024\u672a\u6e80\u306e\u753b\u50cf\u3092\u9664\u5916\u3057\u307e\u3059\u3002", None))
        self.toggleDate.setText(QCoreApplication.translate("FilterSearchPanel", u"\u767b\u9332\u65e5", None))
#if QT_CONFIG(tooltip)
        self.datePresetHost.setToolTip(QCoreApplication.translate("FilterSearchPanel", u"\u753b\u50cf\u3092 DB \u306b\u767b\u9332\u3057\u305f\u65e5\u4ed8 (created_at\u3001\u30ed\u30fc\u30ab\u30eb\u6642\u523b\u306e\u66a6\u65e5) \u3067\u7d5e\u308a\u8fbc\u307f\u307e\u3059", None))
#endif // QT_CONFIG(tooltip)
        self.toggleDataset.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30c7\u30fc\u30bf\u30bb\u30c3\u30c8", None))
        self.labelDataset.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30c7\u30fc\u30bf\u30bb\u30c3\u30c8:", None))
        self.labelDatasetVersion.setText(QCoreApplication.translate("FilterSearchPanel", u"\u7248:", None))
        self.labelDatasetHint.setText(QCoreApplication.translate("FilterSearchPanel", u"\u7248\u3092\u9078\u3070\u306a\u3051\u308c\u3070\u3001\u305d\u306e\u30c7\u30fc\u30bf\u30bb\u30c3\u30c8\u306e\u3069\u308c\u304b\u306e\u7248\u306b\u542b\u307e\u308c\u308b\u753b\u50cf\u3092\u5bfe\u8c61\u306b\u3057\u307e\u3059\u3002", None))
        self.toggleModel.setText(QCoreApplication.translate("FilterSearchPanel", u"\u4f7f\u7528\u30e2\u30c7\u30eb", None))
        self.toggleGeneration.setText(QCoreApplication.translate("FilterSearchPanel", u"\u751f\u6210\u30e1\u30bf\u30c7\u30fc\u30bf", None))
        self.labelGenerationStatus.setText(QCoreApplication.translate("FilterSearchPanel", u"\u72b6\u614b:", None))
        self.labelGenerationTool.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30c4\u30fc\u30eb:", None))
        self.labelGenerationModel.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30e2\u30c7\u30eb:", None))
        self.lineEditGenerationModel.setPlaceholderText(QCoreApplication.translate("FilterSearchPanel", u"\u30e2\u30c7\u30eb\u540d (\u90e8\u5206\u4e00\u81f4)...", None))
        self.labelGenerationLora.setText(QCoreApplication.translate("FilterSearchPanel", u"LoRA:", None))
        self.lineEditGenerationLora.setPlaceholderText(QCoreApplication.translate("FilterSearchPanel", u"LoRA\u540d (\u90e8\u5206\u4e00\u81f4)...", None))
        self.labelGenerationPrompt.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30d7\u30ed\u30f3\u30d7\u30c8:", None))
        self.lineEditGenerationPrompt.setPlaceholderText(QCoreApplication.translate("FilterSearchPanel", u"\u30d7\u30ed\u30f3\u30d7\u30c8 (\u90e8\u5206\u4e00\u81f4)...", None))
        self.labelPendingChanges.setText(QCoreApplication.translate("FilterSearchPanel", u"\u25cf \u672a\u53cd\u6620\u306e\u5909\u66f4\u304c\u3042\u308a\u307e\u3059", None))
#if QT_CONFIG(tooltip)
        self.labelPendingChanges.setToolTip(QCoreApplication.translate("FilterSearchPanel", u"\u300c\u691c\u7d22\u5b9f\u884c\u300d\u3092\u62bc\u3059\u3068\u3001\u3044\u307e\u306e\u6761\u4ef6\u3067\u691c\u7d22\u3057\u307e\u3059", None))
#endif // QT_CONFIG(tooltip)
        self.buttonClear.setText(QCoreApplication.translate("FilterSearchPanel", u"\u30af\u30ea\u30a2", None))
        self.buttonApply.setText(QCoreApplication.translate("FilterSearchPanel", u"\u691c\u7d22\u5b9f\u884c", None))
    # retranslateUi

